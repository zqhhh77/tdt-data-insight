import base64
import hashlib

from ..config import ROOT

_directory = ROOT / "report-templates"
_vendor = _directory / "echarts-6.0.0"
CHART_SCRIPTS = tuple(
    path.read_text(encoding="utf-8") for path in (_vendor / "dist/echarts.min.js", _directory / "charts.js")
)
FILTER_SCRIPT = (_directory / "filters.js").read_text(encoding="utf-8")
CHART_LICENSE = "\n".join(
    (_vendor / name).read_text(encoding="utf-8") for name in ("NOTICE", "LICENSE", "licenses/LICENSE-d3")
)
_hashes = " ".join(
    "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"
    for script in (*CHART_SCRIPTS, FILTER_SCRIPT)
)
REPORT_CSP = (
    f"default-src 'none'; script-src {_hashes}; style-src 'unsafe-inline'; "
    "img-src data:; base-uri 'none'; form-action 'none'"
)
# Keep the original trusted filter script usable in previously published snapshots.
REPORT_PREVIEW_CSP = REPORT_CSP.replace(
    "script-src ",
    "script-src 'sha256-rRsUt5pCjyn7b0GzMqZnCBiUIPUoeg9hIwDrV+qn7SA=' "
    "'sha256-cFo38yT0FanqcRUFIiQgrQg2X94Ty7Y7fqQirdGXmWI=' "
    "'sha256-pgdfQy564R6rLBZbGPtBdoDXD4SQ5thfD4rh/CzjNec=' "
    "'sha256-2h/pQomZNWkXfJUv0OFlt6i+4rP0249hG2/tEL8rz8U=' "
    "'sha256-E9IkZpagO6GTVRvW80xFyZaj54SaiNKPVAKBpe6YTaY=' "
    "'sha256-pFKM5ZkcdX+9OWkM/rQaCUJN6u7wP49W3cUVNI1oe9k=' ",
)
