#!/usr/bin/env python3
"""Build write/data.comp for the range-coded LZ77 decoder in decomp.c.

Stream format (base-255 range coder, radix 255, bytes stored as digit+1):

  token_count = get_integer(9, ctx 0)
  repeated token_count times:
    flag = get_bit(1)            1 = match, 0 = literal
    literal: sign = get_bit(8); magnitude = get_integer(4, ctx 9)
             byte = (1-2*sign) * magnitude   (low 8 bits)
    match:   dist = get_integer(5, ctx 2) + 1
             len  = get_integer(2, ctx 3) + 1
             copy len bytes from output[-dist:] (overlap allowed)

get_integer(off, ctx_in) uses ctx = ctx_in*99, a unary length prefix on
contexts (off+1+ctx), (off+2+ctx), ... and payload bits on context ctx.
The decoded buffer is printed with printf("%s"), so the token stream
covers data.txt followed by a terminating NUL.
"""

import math
import os
import subprocess
import sys
import time

RADIX = 255
MAXCTX = 1024
INF = 1e300


class CodecError(Exception):
    pass


def iter_int_bits(val, off, ctx_in):
    if val < 0:
        raise CodecError(f"negative integer {val}")
    ctx = ctx_in * 99
    result = val + (1 << off)
    bitlen = result.bit_length()
    extra = bitlen - off  # unary symbols, including the terminating 1
    for i in range(extra - 1):
        yield 0, off + 1 + i + ctx
    yield 1, off + extra + ctx
    for i in range(bitlen - 2, -1, -1):
        yield (result >> i) & 1, ctx


def iter_token_bits(tokens):
    yield from iter_int_bits(len(tokens), 9, 0)
    for tok in tokens:
        if tok[0] == "L":
            yield 0, 1
            yield 0, 8
            yield from iter_int_bits(tok[1], 4, 9)
        else:
            _tag, dist, length = tok
            yield 1, 1
            yield from iter_int_bits(dist - 1, 5, 2)
            yield from iter_int_bits(length - 1, 2, 3)


class Encoder:
    def __init__(self):
        self.low = 0
        self.range = 1
        self.ndigits = 0
        self.limit = 1
        self.counts = [0] * (MAXCTX * 2)

    def encode_bit(self, bit, ctx):
        if ctx < 0 or ctx >= MAXCTX:
            raise CodecError(f"context {ctx} out of range")
        if self.range < RADIX:
            self.range *= RADIX
            self.low *= RADIX
            self.ndigits += 1
            self.limit *= RADIX
        c0 = self.counts[ctx * 2]
        c1 = self.counts[ctx * 2 + 1]
        total = c0 + c1 + 2
        split = self.range * (c0 + 1) // total
        if bit == 0:
            if split <= 0:
                raise CodecError(
                    f"unencodable 0-bit ctx={ctx} range={self.range} c0={c0} c1={c1}"
                )
            self.range = split
        else:
            if split >= self.range:
                raise CodecError(
                    f"unencodable 1-bit ctx={ctx} range={self.range} c0={c0} c1={c1}"
                )
            self.low += split
            self.range -= split
        self.counts[ctx * 2 + bit] += 1
        if self.low < 0 or self.range <= 0 or self.low + self.range > self.limit:
            raise CodecError("range invariant broken")

    def finish(self):
        value = self.low
        digits = [0] * self.ndigits
        for i in range(self.ndigits - 1, -1, -1):
            digits[i] = value % RADIX
            value //= RADIX
        if value != 0:
            raise CodecError("code value does not fit in digit budget")
        return bytes(d + 1 for d in digits)


class Decoder:
    def __init__(self, data):
        self.data = data
        self.pos = 0
        self.range = 1
        self.fraction = 0
        self.counts = [0] * (MAXCTX * 2)

    def gc(self):
        if self.pos >= len(self.data):
            raise CodecError("truncated stream")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def get_bit(self, ctx):
        if self.range < RADIX:
            self.range *= RADIX
            self.fraction = self.fraction * RADIX + (self.gc() - 1)
        c0 = self.counts[ctx * 2]
        c1 = self.counts[ctx * 2 + 1]
        split = self.range * (c0 + 1) // (c0 + c1 + 2)
        bit = 1 if self.fraction >= split else 0
        if bit:
            self.fraction -= split
            self.range -= split
        else:
            self.range = split
        if self.fraction < 0 or self.fraction >= self.range or self.range <= 0:
            raise CodecError("decoder fraction escaped range")
        if self.fraction > 2**31 - 1 or self.range > 2**31 - 1:
            raise CodecError("value exceeds C int")
        self.counts[ctx * 2 + bit] += 1
        return bit

    def get_integer(self, off, ctx_in):
        subtract = 1 << off
        result = 1
        ctx = ctx_in * 99
        tmp = off
        while True:
            tmp += 1
            if self.get_bit(tmp + ctx):
                break
        tmp -= 1
        for _ in range(tmp):
            result = (result << 1) | self.get_bit(ctx)
        return result - subtract


def encode_tokens(tokens):
    enc = Encoder()
    for bit, ctx in iter_token_bits(tokens):
        enc.encode_bit(bit, ctx)
    return enc.finish()


def decode_tokens(comp):
    dec = Decoder(comp)
    ntok = dec.get_integer(9, 0)
    out = bytearray()
    for _ in range(ntok):
        if dec.get_bit(1):
            dist = dec.get_integer(5, 2) + 1
            length = dec.get_integer(2, 3) + 1
            if dist < 1 or dist > len(out) or length < 1:
                raise CodecError(f"bad match dist={dist} len={length} at {len(out)}")
            start = len(out) - dist
            for k in range(length):
                out.append(out[start + k])
        else:
            sign = dec.get_bit(8)
            mag = dec.get_integer(4, 9)
            out.append(((1 - 2 * sign) * mag) & 0xFF)
    return bytes(out), dec.pos


def bit_counts(tokens):
    counts = [0] * (MAXCTX * 2)
    for bit, ctx in iter_token_bits(tokens):
        counts[ctx * 2 + bit] += 1
    return counts


def model_bits(counts):
    total = 0.0
    log2 = math.log(2)
    for ctx in range(MAXCTX):
        c0 = counts[ctx * 2]
        c1 = counts[ctx * 2 + 1]
        n = c0 + c1
        if n == 0:
            continue
        total += (-math.lgamma(c0 + 1) - math.lgamma(c1 + 1) + math.lgamma(n + 2)) / log2
    return total


def prices_from_counts(counts):
    price = [[1.0, 1.0] for _ in range(MAXCTX)]
    for ctx in range(MAXCTX):
        c0 = counts[ctx * 2]
        c1 = counts[ctx * 2 + 1]
        tot = c0 + c1 + 2
        price[ctx][0] = -math.log2((c0 + 1) / tot)
        price[ctx][1] = -math.log2((c1 + 1) / tot)
    return price


def uniform_prices():
    return [[1.0, 1.0] for _ in range(MAXCTX)]


def int_cost(val, off, ctx_in, price):
    cost = 0.0
    for bit, ctx in iter_int_bits(val, off, ctx_in):
        cost += price[ctx][bit]
    return cost


def build_cost_tables(price, n):
    lit = [0.0] * 256
    for b in range(256):
        lit[b] = price[1][0] + price[8][0] + int_cost(b, 4, 9, price)
    dist_cost = [0.0] * (n + 1)
    for d in range(1, n + 1):
        dist_cost[d] = int_cost(d - 1, 5, 2, price)
    len_cost = [0.0] * (n + 1)
    for length in range(1, n + 1):
        len_cost[length] = int_cost(length - 1, 2, 3, price)
    return lit, dist_cost, len_cost, price[1][1]


def find_candidates(data):
    """For each position, (dist, max_match_len) against every earlier start."""
    n = len(data)
    pos = [[] for _ in range(256)]
    cands = [[] for _ in range(n)]
    for i in range(n):
        limit = n - i
        plist = pos[data[i]]
        bucket = cands[i]
        di = data
        for j in plist:
            k = 1
            while k < limit and di[j + k] == di[i + k]:
                k += 1
            bucket.append((i - j, k))
        plist.append(i)
    return cands


def intervals_for(cands_i, dist_cost):
    """Lengths covered by the cheapest distance that can provide them."""
    if not cands_i:
        return []
    at = {}
    for dist, max_l in cands_i:
        at.setdefault(max_l, []).append(dist)
    lengths = sorted(at.keys(), reverse=True)
    best = INF
    best_d = None
    out = []
    for idx, length in enumerate(lengths):
        for dist in at[length]:
            cost = dist_cost[dist]
            if cost < best or (cost == best and dist < best_d):
                best = cost
                best_d = dist
        low = 1 if idx + 1 == len(lengths) else lengths[idx + 1] + 1
        out.append((low, length, best_d))
    return out


def parse_dp(data, cands, price):
    n = len(data)
    lit_cost, dist_cost, len_cost, flag_match = build_cost_tables(price, n)
    dp = [INF] * (n + 1)
    dp[0] = 0.0
    back_len = [0] * (n + 1)
    back_dist = [0] * (n + 1)
    for i in range(n):
        base_here = dp[i]
        cost_l = base_here + lit_cost[data[i]]
        if cost_l < dp[i + 1]:
            dp[i + 1] = cost_l
            back_len[i + 1] = 1
            back_dist[i + 1] = 0
        base_match = base_here + flag_match
        for low, high, dist in intervals_for(cands[i], dist_cost):
            base = base_match + dist_cost[dist]
            end0 = i
            for length in range(low, high + 1):
                cost = base + len_cost[length]
                end = end0 + length
                if cost < dp[end]:
                    dp[end] = cost
                    back_len[end] = length
                    back_dist[end] = dist
    if dp[n] >= INF / 2:
        raise CodecError("no parse")
    tokens = []
    i = n
    while i > 0:
        length = back_len[i]
        dist = back_dist[i]
        if length <= 0 or i - length < 0:
            raise CodecError(f"bad backpointer at {i}")
        if dist == 0:
            if length != 1:
                raise CodecError("literal backpointer")
            tokens.append(("L", data[i - 1]))
        else:
            tokens.append(("M", dist, length))
        i -= length
    tokens.reverse()
    return tokens, dp[n]


def tokens_roundtrip(tokens, payload):
    produced = bytearray()
    for tok in tokens:
        if tok[0] == "L":
            produced.append(tok[1])
        else:
            _tag, dist, length = tok
            start = len(produced) - dist
            if dist < 1 or start < 0:
                raise CodecError("match escapes")
            for k in range(length):
                produced.append(produced[start + k])
    if bytes(produced) != payload:
        raise CodecError("token reconstruction mismatch")


def stats(tokens, payload):
    lits = sum(1 for t in tokens if t[0] == "L")
    matches = len(tokens) - lits
    matched = sum(t[2] for t in tokens if t[0] == "M")
    return lits, matches, matched, len(payload) - matched


def c_stdout(decomp_bin, comp):
    proc = subprocess.run(
        [decomp_bin], input=comp, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    if proc.returncode != 0:
        raise CodecError(f"decomp exit {proc.returncode}: {proc.stderr[:200]!r}")
    return proc.stdout


def selftest(decomp_bin):
    samples = [
        b"a",
        b"hello",
        b"aaaaaaa",
        b"abcabcabc",
        b"hi hi hi",
        bytes([226, 128, 147, 10, 255, 128]),
        b"The Lempel\xe2\x80\x93Ziv method " * 3,
    ]
    for original in samples:
        payload = original + b"\x00"
        tokens = [("L", b) for b in payload]
        comp = encode_tokens(tokens)
        decoded, consumed = decode_tokens(comp)
        if decoded != payload or consumed != len(comp):
            raise CodecError(f"literal roundtrip failed for {original!r}")
        out = c_stdout(decomp_bin, comp)
        if out != original:
            raise CodecError(
                f"C literal mismatch {original!r}: got {out!r} ({len(out)} bytes)"
            )
        # Integer coder sweep (header-sized and offset-sized values).
    enc = Encoder()
    values = []
    for off, ctx_in, val in (
        [(9, 0, v) for v in (0, 1, 9, 100, 511, 512, 513, 4000)]
        + [(5, 2, v) for v in (0, 1, 31, 32, 33, 1000)]
        + [(2, 3, v) for v in (0, 1, 3, 4, 5, 20, 100)]
        + [(4, 9, v) for v in range(0, 256)]
    ):
        for bit, ctx in iter_int_bits(val, off, ctx_in):
            enc.encode_bit(bit, ctx)
        values.append((off, ctx_in, val))
    blob = enc.finish()
    dec = Decoder(blob)
    for off, ctx_in, val in values:
        got = dec.get_integer(off, ctx_in)
        if got != val:
            raise CodecError(f"integer {val} off={off} decoded as {got}")
    if dec.pos != len(blob):
        raise CodecError("integer sweep did not consume the stream")
    print("selftest ok", flush=True)


def compress(payload, cands, rounds=8):
    best = None
    price = uniform_prices()
    for rnd in range(rounds):
        t0 = time.time()
        tokens, est = parse_dp(payload, cands, price)
        tokens_roundtrip(tokens, payload)
        counts = bit_counts(tokens)
        info = model_bits(counts)
        try:
            comp = encode_tokens(tokens)
        except CodecError as exc:
            print(f"round {rnd}: encode failed: {exc}", flush=True)
            price = prices_from_counts(counts)
            continue
        decoded, consumed = decode_tokens(comp)
        if decoded != payload or consumed != len(comp):
            raise CodecError(f"round {rnd} python roundtrip failed")
        lits, matches, matched, lit_bytes = stats(tokens, payload)
        print(
            f"round {rnd}: bytes={len(comp)} tokens={len(tokens)} "
            f"lits={lits} matches={matches} matched_bytes={matched} "
            f"lit_bytes={lit_bytes} info_bytes={info / math.log2(RADIX):.1f} "
            f"dp={est:.1f} time={time.time() - t0:.2f}s",
            flush=True,
        )
        if best is None or len(comp) < len(best[0]):
            best = (comp, tokens)
        price = prices_from_counts(counts)
    if best is None:
        raise CodecError("every round failed to encode")
    return best


def compile_decomp():
    src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "decomp.c")
    bin_path = "/tmp/decomp"
    subprocess.check_call(["gcc", "-O2", "-Wall", "-o", bin_path, src])
    return bin_path


def main():
    decomp_bin = compile_decomp()
    selftest(decomp_bin)
    if "--selftest" in sys.argv:
        return
    here = os.path.dirname(os.path.abspath(__file__))
    data_path = os.path.join(here, "data.txt")
    out_path = os.path.join(here, "data.comp")
    original = open(data_path, "rb").read()
    payload = original + b"\x00"
    print(f"payload {len(payload)} bytes, finding matches...", flush=True)
    t0 = time.time()
    cands = find_candidates(payload)
    print(f"matches found in {time.time() - t0:.2f}s", flush=True)
    comp, _tokens = compress(payload, cands, rounds=8)
    produced = c_stdout(decomp_bin, comp)
    if produced != original:
        raise SystemExit(f"C mismatch: {len(produced)} vs {len(original)}")
    with open(out_path, "wb") as fh:
        fh.write(comp)
    print(f"wrote {out_path} ({len(comp)} bytes)", flush=True)
    if len(comp) > 2500:
        raise SystemExit(f"too big: {len(comp)} > 2500")


if __name__ == "__main__":
    main()
