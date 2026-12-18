"""Replacing only a node's push token: the body/line parser the sketch runs, compiled and driven.

POST /prov/push-token and USB `PROV SET` both go through firmware/hear_node/hear_ptoken.h. The
signed body is exactly what tools/hear_node_token.py's net_body() sends (docs/hear-node-push-
tokens.md): `ptoken=<hex> crc=<8 hex>`, CRC-32 (zlib) of everything before ` crc=`.
"""
import ctypes
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from tests import hear_auth_lib as HA

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "firmware" / "hear_node"
LIB = ROOT / "firmware" / "lib" / "hear_platform" / "src"


def net_body(token: bytes) -> bytes:
    """tools/hear_node_token.py net_body(), byte for byte."""
    line = b"ptoken=" + token.hex().encode()
    return line + b" crc=%08x" % (zlib.crc32(line) & 0xFFFFFFFF)


def signed(line: bytes) -> bytes:
    return line + b" crc=%08x" % (zlib.crc32(line) & 0xFFFFFFFF)


@pytest.fixture(scope="module")
def pt(tmp_path_factory):
    cc = shutil.which("cc")
    if cc is None:
        pytest.skip("no cc on PATH: hear_ptoken.h was NOT executed by this run")
    d = tmp_path_factory.mktemp("ptoken")
    (d / "w.c").write_text(
        '#include "hear_ptoken.h"\n'
        "const char *w_parse(const char *b, size_t n, char *out)"
        "{ return hear_ptoken_parse(b, n, out, HEAR_PROV_TOKEN_MAX + 1); }\n"
        "const char *w_usb(const char *l, char *out)"
        "{ return hear_ptoken_parse_usb(l, out, HEAR_PROV_TOKEN_MAX + 1); }\n"
        "int w_is_usb(const char *l){ return hear_ptoken_is_usb(l); }\n"
        "const char *w_cap(void){ return HEAR_PTOKEN_CAP; }\n")
    so = d / "w.so"
    r = subprocess.run([cc, "-std=c99", "-O2", "-fPIC", "-shared", "-Wall", "-Werror",
                        "-I", str(FW), "-I", str(LIB), str(d / "w.c"), "-o", str(so)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lib = ctypes.CDLL(str(so))
    lib.w_parse.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p]
    lib.w_parse.restype = ctypes.c_char_p
    lib.w_usb.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.w_usb.restype = ctypes.c_char_p
    lib.w_is_usb.argtypes = [ctypes.c_char_p]
    lib.w_cap.restype = ctypes.c_char_p
    return lib


def parse(pt, body: bytes):
    out = ctypes.create_string_buffer(129)
    why = pt.w_parse(body, len(body), out)
    return (why.decode() if why else None), out.value


TOKEN = b"k9Q2-node-token_0123456789abcdefABCDEF"


class TestTheBodyTheToolSends:
    def test_the_tools_body_sets_that_token(self, pt):
        assert parse(pt, net_body(TOKEN)) == (None, TOKEN)

    def test_a_trailing_newline_is_tolerated(self, pt):
        assert parse(pt, net_body(TOKEN) + b"\r\n") == (None, TOKEN)

    def test_a_128_byte_token_is_the_largest_taken(self, pt):
        assert parse(pt, net_body(b"x" * 128)) == (None, b"x" * 128)

    def test_twin_129_bytes_is_refused(self, pt):
        assert parse(pt, net_body(b"x" * 129)) == ("body too long", b"")

    def test_one_byte_is_a_token(self, pt):
        assert parse(pt, net_body(b"a")) == (None, b"a")


class TestRefusals:
    def test_a_bad_crc_is_refused(self, pt):
        b = net_body(TOKEN)
        bad = b[:-1] + (b"0" if b[-1:] != b"0" else b"1")
        assert parse(pt, bad) == ("bad crc", b"")

    def test_no_crc_is_refused(self, pt):
        assert parse(pt, b"ptoken=" + TOKEN.hex().encode()) == ("missing crc", b"")

    def test_odd_hex_is_refused(self, pt):
        assert parse(pt, signed(b"ptoken=" + TOKEN.hex().encode()[:-1])) == ("bad hex", b"")

    def test_a_nul_in_the_token_is_refused(self, pt):
        assert parse(pt, signed(b"ptoken=61006263")) == ("bad hex", b"")

    def test_a_nul_in_the_body_is_refused(self, pt):
        assert parse(pt, b"ptoken=61\x0062 crc=00000000") == ("NUL in body", b"")

    @pytest.mark.parametrize("tok", [b"a b", b"a\tb", b"ab\n", b"\x7fab"])
    def test_whitespace_or_control_bytes_are_refused(self, pt, tok):
        assert parse(pt, net_body(tok)) == ("whitespace or control byte in token", b"")

    def test_an_empty_token_is_refused(self, pt):
        assert parse(pt, signed(b"ptoken=")) == ("empty token", b"")

    def test_another_field_is_not_a_ptoken_body(self, pt):
        assert parse(pt, signed(b"atoken=6162")) == ("not a ptoken body", b"")

    def test_a_second_field_is_refused(self, pt):
        assert parse(pt, signed(b"ptoken=6162 atoken=6162")) == ("bad hex", b"")


class TestUsb:
    def test_prov_set_carries_the_same_signed_body(self, pt):
        out = ctypes.create_string_buffer(129)
        assert pt.w_usb(b"PROV SET " + net_body(TOKEN), out) is None
        assert out.value == TOKEN

    def test_twin_a_bad_crc_over_usb_is_refused(self, pt):
        out = ctypes.create_string_buffer(129)
        b = net_body(TOKEN)
        assert pt.w_usb(b"PROV SET " + b[:-8] + b"00000000", out) == b"bad crc"

    def test_prov_set_is_told_apart_from_a_full_prov_record(self, pt):
        assert (pt.w_is_usb(b"PROV SET ptoken=61 crc=0"), pt.w_is_usb(b"PROV v=1 node=x"),
                pt.w_is_usb(b"PROV?")) == (1, 0, 0)


class TestTheRoute:
    def test_the_capability_name_is_the_one_the_tool_looks_for(self, pt):
        assert pt.w_cap() == b"prov_push_token_v1"

    def test_the_route_needs_the_admin_token(self):
        auth = HA.load()
        if auth is None:
            pytest.skip("no cc on PATH: hear_auth.h was NOT executed by this run")
        # The middleware classifies the path (the query string never reaches it), and only the
        # X-Hear-Auth header is compared: a ?token= request carries no header and is refused.
        assert auth.w_class(b"/prov/push-token", 0) == HA.ADMIN
        assert auth.w_tok(b"admin-tok", None) == 0

    def test_twin_the_header_opens_it(self):
        auth = HA.load()
        if auth is None:
            pytest.skip("no cc on PATH: hear_auth.h was NOT executed by this run")
        assert auth.w_tok(b"admin-tok", b"admin-tok") == 1
