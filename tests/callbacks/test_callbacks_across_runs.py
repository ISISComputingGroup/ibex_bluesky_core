# pyright: reportMissingParameterType=false
"""Callbacks must behave the same on every run, and ignore non-primary event streams."""

from pathlib import Path
from unittest.mock import patch

import bluesky.plans as bp
import bluesky.preprocessors as bpp
import matplotlib.pyplot as plt
import pytest
from bluesky.run_engine import RunEngine
from ophyd_async.core import soft_signal_rw
from ophyd_async.sim import SimMotor

from ibex_bluesky_core.callbacks import (
    HumanReadableFileCallback,
    LiveFit,
    LiveFitLogger,
    LivePlot,
)
from ibex_bluesky_core.fitting import Linear


@pytest.fixture
def devices():
    motor = SimMotor("mot")
    det = soft_signal_rw(float, 1.0, name="det")
    err = soft_signal_rw(float, 0.5, name="err")
    return motor, det, err


def test_live_fit_with_yerr_can_be_reused_across_runs(RE: RunEngine, devices):
    motor, det, err = devices
    live_fit = LiveFit(Linear.fit(), y="det", x="mot", yerr="err")

    for _ in range(2):
        RE(bpp.subs_wrapper(bp.scan([det, err], motor, 0, 4, 5), [live_fit]))

        assert len(live_fit.weight_data) == len(live_fit.ydata) == 5
        assert live_fit.result is not None


def test_live_plot_with_yerr_can_be_reused_across_runs(RE: RunEngine, devices):
    motor, det, err = devices
    _, ax = plt.subplots()
    live_plot = LivePlot(y="det", x="mot", yerr="err", ax=ax)

    for _ in range(2):
        RE(bpp.subs_wrapper(bp.scan([det, err], motor, 0, 4, 5), [live_plot]))

        assert len(live_plot.yerr_data) == 5
        assert len(live_plot.current_line.get_xdata()) == 5


def test_live_fit_logger_writes_only_current_run(RE: RunEngine, devices, tmp_path: Path):
    motor, det, _ = devices
    live_fit = LiveFit(Linear.fit(), y="det", x="mot")
    logger = LiveFitLogger(live_fit, y="det", x="mot", postfix="", output_dir=tmp_path)

    with (
        patch("ibex_bluesky_core.callbacks._fitting.get_instrument", return_value="INST"),
        patch("ibex_bluesky_core.callbacks._fitting.os.chmod"),
    ):
        RE(bpp.subs_wrapper(bp.scan([det], motor, 0, 4, 5), [live_fit, logger]))
        RE(bpp.subs_wrapper(bp.scan([det], motor, 10, 14, 5), [live_fit, logger]))

    rows = logger.filename.read_text().split("x,y,modelled y")[1].strip().splitlines()
    assert len(rows) == 5
    assert float(rows[0].split(",")[0]) == pytest.approx(10.0)


def test_human_readable_file_ignores_baseline_stream(RE: RunEngine, devices, tmp_path: Path):
    motor, det, _ = devices
    temperature = soft_signal_rw(float, 300.0, name="temperature")
    callback = HumanReadableFileCallback(["mot", "det"], output_dir=tmp_path)

    with (
        patch("ibex_bluesky_core.callbacks._file_logger.get_instrument", return_value="INST"),
        patch("ibex_bluesky_core.callbacks._file_logger.os.chmod"),
    ):
        RE(
            bpp.subs_wrapper(
                bpp.baseline_wrapper(bp.scan([det], motor, 0, 4, 5), [temperature]), [callback]
            )
        )

    assert callback.filename is not None
    data_lines = callback.filename.read_text().split("mot(mm),det\n")[1].strip().splitlines()
    assert len(data_lines) == 5


def test_human_readable_file_header_matches_rows_with_duplicate_fields(
    RE: RunEngine, devices, tmp_path: Path
):
    motor, det, _ = devices
    callback = HumanReadableFileCallback(["mot", "det", "mot"], output_dir=tmp_path)

    with (
        patch("ibex_bluesky_core.callbacks._file_logger.get_instrument", return_value="INST"),
        patch("ibex_bluesky_core.callbacks._file_logger.os.chmod"),
    ):
        RE(bpp.subs_wrapper(bp.scan([det], motor, 0, 1, 2), [callback]))

    assert callback.filename is not None
    header, *rows = callback.filename.read_text().strip().splitlines()[-3:]
    for row in rows:
        assert len(row.split(",")) == len(header.split(","))
