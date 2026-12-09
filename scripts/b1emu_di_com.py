"""Register B1Emu.Company as a Windows COM Automation server using pywin32."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from b1emu_lib.di_bridge import Company

try:
    from win32com.server.register import UseCommandLine
    from win32com.server.util import wrap
except ImportError:
    raise SystemExit("Install pywin32 with the Windows Python interpreter used for registration.") from None


class EmulatedCompany(Company):
    _reg_clsid_ = "{FA3951C4-3E82-439C-A55A-BD5618A2DEFE}"
    _reg_progid_ = "B1Emu.Company"
    _reg_desc_ = "B1Emu read-only Company Automation bridge"
    _reg_clsctx_ = 4  # CLSCTX_LOCAL_SERVER

    def __init__(self):
        super().__init__(wrap=wrap)


if __name__ == "__main__":
    UseCommandLine(EmulatedCompany)
