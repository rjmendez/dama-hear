"""The node's route policy and token checks, EXECUTED (firmware/hear_node/hear_auth.h).

hear_node.ino's one middleware calls hear_route_class() for every request and hear_token_ok() for
the X-Hear-Auth header; /update calls hear_ota_allowed(); an unenrolled node's fallback-AP password
comes from hear_ap_pass_hex(). Each value below is what the compiled header returns.
"""
import ctypes

import pytest

from tests import hear_auth_lib as HA


@pytest.fixture(scope="module")
def lib():
    lib = HA.load()
    if lib is None:
        pytest.skip("no cc on PATH: hear_auth.h could not be compiled, so the route policy was NOT "
                    "executed by this run")
    return lib


def _cls(lib, uri, read=True):
    return lib.w_class(uri.encode() if uri is not None else None, 1 if read else 0)


#: Every route the owner named for admin auth on 2026-12-16, plus the privileged ones that
#: already needed it.
ADMIN_ROUTES = ["/audio", "/sd", "/ls", "/log", "/gpsraw", "/dsp", "/tp", "/detections", "/pins",
                "/reboot", "/pinsweep", "/format", "/ppsv", "/tplen", "/gpspins", "/gpsbaud",
                "/i2c", "/perf", "/ota", "/pps"]


class TestDataAndAudioNeedTheToken:
    @pytest.mark.parametrize("uri", ADMIN_ROUTES)
    def test_get_is_admin(self, lib, uri):
        assert _cls(lib, uri, read=True) == HA.ADMIN

    @pytest.mark.parametrize("uri", ADMIN_ROUTES)
    def test_post_is_admin(self, lib, uri):
        assert _cls(lib, uri, read=False) == HA.ADMIN

    @pytest.mark.parametrize("uri", ["/nonexistent", "/status/", "/STATUS", "/audio?from=1",
                                     "//status", "", "/sd/../status"])
    def test_anything_not_listed_open_is_admin(self, lib, uri):
        assert _cls(lib, uri) == HA.ADMIN

    def test_a_null_uri_is_admin(self, lib):
        assert _cls(lib, None) == HA.ADMIN


class TestWhatStaysOpen:
    @pytest.mark.parametrize("uri", ["/", "/status", "/gate"])
    def test_open_for_read(self, lib, uri):
        assert _cls(lib, uri, read=True) == HA.OPEN

    def test_twin_post_gate_writes_the_floor_and_is_admin(self, lib):
        assert _cls(lib, "/gate", read=False) == HA.ADMIN

    def test_twin_post_status_is_admin(self, lib):
        assert _cls(lib, "/status", read=False) == HA.ADMIN

    def test_update_decides_in_its_own_upload_handler(self, lib):
        assert (_cls(lib, "/update", True), _cls(lib, "/update", False)) == (HA.OTA, HA.OTA)


class TestTheToken:
    def test_the_header_name_is_the_one_flash_py_sends(self, lib):
        assert lib.w_hdr() == b"X-Hear-Auth"

    def test_the_right_token_passes(self, lib):
        assert lib.w_tok(b"s3cret-token", b"s3cret-token") == 1

    @pytest.mark.parametrize("given", [b"s3cret-tokem", b"s3cret-toke", b"s3cret-token ",
                                       b"", b"S3cret-token"])
    def test_any_other_string_fails(self, lib, given):
        assert lib.w_tok(b"s3cret-token", given) == 0

    def test_no_configured_token_accepts_nothing_not_even_empty(self, lib):
        assert (lib.w_tok(b"", b""), lib.w_tok(b"", b"anything"), lib.w_tok(None, None)) == (0, 0, 0)

    def test_a_missing_header_fails(self, lib):
        assert lib.w_tok(b"s3cret-token", None) == 0


class TestUpdateStaysRecoverable:
    def test_with_a_token_configured_only_the_token_opens_it(self, lib):
        assert (lib.w_ota(1, 1, 0), lib.w_ota(1, 1, 1)) == (1, 1)

    def test_with_a_token_configured_the_ap_is_no_way_round_it(self, lib):
        assert (lib.w_ota(1, 0, 1), lib.w_ota(1, 0, 0)) == (0, 0)

    def test_with_no_token_the_fallback_ap_still_takes_an_image(self, lib):
        assert lib.w_ota(0, 0, 1) == 1

    def test_with_no_token_the_site_network_does_not(self, lib):
        assert lib.w_ota(0, 0, 0) == 0


class TestTheUnenrolledApPassword:
    def _pw(self, lib, words, cap=64):
        arr = (ctypes.c_uint * len(words))(*words)
        out = ctypes.create_string_buffer(cap)
        n = lib.w_ap(arr, len(words), out, cap)
        return n, out.value.decode()

    def test_three_rng_words_make_24_hex_characters(self, lib):
        assert self._pw(lib, [0xdeadbeef, 0x00000001, 0x89abcdef]) == (
            24, "deadbeef0000000189abcdef")

    def test_too_small_a_buffer_writes_nothing(self, lib):
        assert self._pw(lib, [1, 2, 3], cap=24)[0] == 0

    def test_twin_an_exact_buffer_is_enough(self, lib):
        assert self._pw(lib, [1, 2, 3], cap=25) == (24, "000000010000000200000003")
