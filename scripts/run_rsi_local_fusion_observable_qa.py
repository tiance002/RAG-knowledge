"""Opt-in fusion evidence for an isolated native F5 QA process."""

from functools import wraps
import os
from pathlib import Path
import sys

from rsik.f5_fusion_rank_capture import observe_weighted_rrf


def install_fusion_observation(isolated_host):
    """Attach to the existing isolated host without changing its inputs or results."""
    instrument = isolated_host._instrument

    @wraps(instrument)
    def instrument_with_fusion(host, *args, **kwargs):
        instrument(host, *args, **kwargs)
        from app.services import retrieval

        retrieval.weighted_rrf = observe_weighted_rrf(retrieval.weighted_rrf, lambda: host.context)

    isolated_host._instrument = instrument_with_fusion


def main():
    tools = Path(os.getenv("RSI_F5_HOST_TOOLS",
        str(Path(__file__).resolve().parent / "rsi_host_tools"))).resolve(strict=True)
    sys.path.insert(0, str(tools))
    import f5_isolated_host
    import f5_local_live_qa

    install_fusion_observation(f5_isolated_host)
    # The existing native tool still owns command validation, meter, and transport.
    return f5_local_live_qa.main()


if __name__ == "__main__":
    raise SystemExit(main())
