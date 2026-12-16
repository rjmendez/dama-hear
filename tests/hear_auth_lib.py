"""firmware/hear_node/hear_auth.h, compiled with cc and loaded through ctypes, once per session.

Shared by the tests that need the node's own route and token decisions executed rather than read.
Returns None when no compiler is on PATH; callers skip and say so.
"""
import ctypes
import functools
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HDR = ROOT / "firmware" / "hear_node" / "hear_auth.h"

OPEN, ADMIN, OTA = 0, 1, 2


@functools.lru_cache(maxsize=1)
def load():
    cc = shutil.which("cc")
    if cc is None:
        return None
    d = Path(tempfile.mkdtemp(prefix="hear_auth_"))
    (d / "w.c").write_text(
        '#include "%s"\n' % HDR
        + "int w_class(const char*u,int r){return hear_route_class(u,r);}\n"
          "int w_tok(const char*w,const char*g){return hear_token_ok(w,g);}\n"
          "int w_ota(int c,int t,int a){return hear_ota_allowed(c,t,a);}\n"
          "unsigned long w_ap(const unsigned*w,int n,char*o,unsigned long c)"
          "{return (unsigned long)hear_ap_pass_hex((const uint32_t*)w,n,o,c);}\n"
          "const char*w_hdr(void){return HEAR_AUTH_HEADER;}\n")
    so = d / "hear_auth.so"
    subprocess.run([cc, "-std=c99", "-Wall", "-Werror", "-shared", "-fPIC", "-o", str(so),
                    str(d / "w.c")], check=True)
    lib = ctypes.CDLL(str(so))
    lib.w_class.argtypes = [ctypes.c_char_p, ctypes.c_int]
    lib.w_tok.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.w_ota.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
    lib.w_ap.argtypes = [ctypes.POINTER(ctypes.c_uint), ctypes.c_int, ctypes.c_char_p,
                         ctypes.c_ulong]
    lib.w_ap.restype = ctypes.c_ulong
    lib.w_hdr.restype = ctypes.c_char_p
    return lib
