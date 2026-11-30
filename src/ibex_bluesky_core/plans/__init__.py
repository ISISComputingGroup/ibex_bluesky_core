"""Core plans."""

import logging
from collections.abc import Callable, Generator, Mapping, Sequence
from typing import Any, TypedDict

import bluesky.plans as bp
import matplotlib.pyplot as plt
import numpy as np
from bluesky import plan_stubs as bps
from bluesky.preprocessors import subs_wrapper
from bluesky.protocols import NamedMovable
from bluesky.utils import Msg
from lmfit import Parameters
from matplotlib.axes import Axes
from ophyd_async.plan_stubs import ensure_connected

from ibex_bluesky_core.callbacks import ISISCallbacks
from ibex_bluesky_core.devices.block import BlockWriteConfig, block_rw
from ibex_bluesky_core.devices.simpledae import (
    MultiRegionOfInterestReducer,
    PeriodPerPointController,
    RunPerPointController,
    SimpleDae,
    Waiter,
    check_dae_strategies,
    monitor_normalising_dae,
    multi_roi_dae,
)
from ibex_bluesky_core.fitting import FitMethod
from ibex_bluesky_core.plan_stubs import call_qt_aware, polling_plan
from ibex_bluesky_core.utils import NamedReadableAndMovable, average_model_results, centred_pixel

__all__ = [
    "NamedReadableAndMovable",
    "RockingScanResult",
    "adaptive_scan",
    "motor_adaptive_scan",
    "motor_rocking_scan",
    "motor_scan",
    "polling_plan",
    "rocking_scan",
    "scan",
]

logger = logging.getLogger(__name__)


def _get_additional_md(
    dae: "SimpleDae", *, periods: bool, save_run: bool
) -> Generator[Msg, None, dict[str, Any]]:
    if periods and save_run:
        run_number = yield from bps.rd(dae.current_or_next_run_number_str)
        return {"run_number": run_number}
    else:
        yield from bps.null()
        return {}


def scan(  # ruff:ignore[too-many-arguments]
    dae: "SimpleDae",
    block: NamedMovable[float],
    start: float,
    stop: float,
    num: int,
    *,
    model: FitMethod | None = None,
    periods: bool = True,
    save_run: bool = False,
    rel: bool = False,
    md: dict[Any, Any] | None = None,
) -> Generator[Msg, None, ISISCallbacks]:
    """Scan the DAE against a Movable.

    Args:
        dae: the simple DAE object to use.
        block: a movable to move during the scan.
        start: the starting position.
        stop: the final position.
        num: the number of points to make.
        model: the fit method to use.
        periods: whether or not to use software periods.
        save_run: whether or not to save run.
        rel: whether or not to scan around the current position or use absolute positions.
        md: Arbitrary metadata to include in this scan.

    """
    yield from ensure_connected(dae, block)  # type: ignore

    yield from call_qt_aware(plt.close, "all")
    _, ax = yield from call_qt_aware(plt.subplots)

    yield from bps.mv(dae.number_of_periods, num if periods else 1)

    icc = _set_up_fields_and_icc(block, dae, model, periods, save_run, ax)

    additional_md = yield from _get_additional_md(dae, periods=periods, save_run=save_run)

    @icc
    def _inner() -> Generator[Msg, None, None]:
        if rel:
            plan = bp.rel_scan
        else:
            plan = bp.scan
        yield from plan([dae], block, start, stop, num=num, md=additional_md | (md or {}))

    yield from _inner()

    return icc


def _set_up_fields_and_icc(  # ruff:ignore[too-many-arguments]
    block: NamedMovable[Any],
    dae: "SimpleDae",
    model: FitMethod | None,
    periods: bool,
    save_run: bool,
    ax: Axes | None = None,
    *,
    roi_name: str | None = None,
) -> ISISCallbacks:
    fields = [block.name]

    if periods:
        fields.append(dae.period_num.name)  # type: ignore
    elif save_run:
        fields.append(dae.controller.run_number.name)  # type: ignore

    if roi_name is None:
        y = dae.reducer.intensity  # type: ignore
        yerr = dae.reducer.intensity_stddev  # type: ignore
        postfix = ""

    else:
        y = getattr(dae.reducer, roi_name)
        yerr = getattr(dae.reducer, f"{roi_name}_err")
        postfix = f"_{roi_name}"

    return ISISCallbacks(
        y=y.name,
        yerr=yerr.name,
        x=block.name,
        measured_fields=fields,
        fit=model,
        ax=ax,
        live_fit_logger_postfix=postfix,
        human_readable_file_postfix=postfix,
        plot_png_postfix=postfix,
    )


class RockingScanResult(TypedDict):
    """Result from the :py:obj:`rocking_scan` plan."""

    callbacks: dict[str, ISISCallbacks]
    """Callbacks for each region of interest, keyed by ROI name."""
    fit_avg: Parameters | None
    """Averaged fit parameters of all regions of interest, or :py:obj:`None` if any fit failed."""


def rocking_scan(  # ruff:ignore[too-many-arguments]
    dae: SimpleDae[
        PeriodPerPointController | RunPerPointController, Waiter, MultiRegionOfInterestReducer
    ],
    block: NamedMovable[float],
    start: float,
    stop: float,
    num: int,
    *,
    model: FitMethod,
    average_method: Callable[[Sequence[Parameters]], Parameters] = average_model_results,
    periods: bool = True,
    save_run: bool = False,
    rel: bool = False,
    md: dict[Any, Any] | None = None,
) -> Generator[Msg, None, RockingScanResult]:
    """Scan the DAE against a Movable, fitting each ROI independently, and averaging the results.

    Fits the same model to each region of interest exposed by the DAE's
    :py:obj:`~ibex_bluesky_core.devices.simpledae.MultiRegionOfInterestReducer`, plotting
    each ROI on its own axes. Once the scan has finished, the fits are averaged.

    Args:
        dae: the simple DAE object to use. Its reducer must be a
            :py:obj:`~ibex_bluesky_core.devices.simpledae.MultiRegionOfInterestReducer`.
        block: a movable to move during the scan.
        start: the starting position.
        stop: the final position.
        num: the number of points to make.
        model: the fit method to apply to each region.
        average_method: method of averaging the results from the fits of all ROIs.
        periods: whether or not to use software periods.
        save_run: whether or not to save run.
        rel: whether or not to scan around the current position or use absolute positions.
        md: Arbitrary metadata to include in this scan.

    Returns:
        A :py:obj:`RockingScanResult` containing the callbacks for each ROI and the
        averaged fit parameters, which are :py:obj:`None` if any ROI fit failed.

    """
    check_dae_strategies(
        dae,
        expected_controller=PeriodPerPointController if periods else RunPerPointController,
        expected_reducer=MultiRegionOfInterestReducer,
    )
    yield from ensure_connected(dae, block)  # type: ignore
    yield from bps.mv(dae.number_of_periods, num if periods else 1)

    roi_names = list(dae.reducer.detector_rois)
    yield from call_qt_aware(plt.close, "all")
    _, axes = yield from call_qt_aware(plt.subplots, nrows=len(roi_names), squeeze=False)
    callbacks = {
        roi_name: _set_up_fields_and_icc(
            block, dae, model, periods, save_run, ax, roi_name=roi_name
        )
        for roi_name, ax in zip(roi_names, np.ravel(axes), strict=True)
    }

    additional_md = yield from _get_additional_md(dae, periods=periods, save_run=save_run)
    plan = bp.rel_scan if rel else bp.scan
    yield from subs_wrapper(
        plan([dae], block, start, stop, num=num, md=additional_md | (md or {})),
        [sub for icc in callbacks.values() for sub in icc.subs],
    )

    fits = {roi_name: icc.live_fit.result.params for roi_name, icc in callbacks.items()}
    failed = [roi_name for roi_name, fit in fits.items() if fit is None]
    for roi_name in failed:
        logger.warning("Fit for ROI '%s' failed", roi_name)
    fit_avg = None if failed else average_method(list(fits.values()))

    logger.info("Finished rocking scan, fits = %s, avg = %s", fits, fit_avg)
    return {"callbacks": callbacks, "fit_avg": fit_avg}


def motor_rocking_scan(  # ruff:ignore[too-many-arguments]
    block_name: str,
    start: float,
    stop: float,
    num: int,
    *,
    frames: int,
    rois: Mapping[str, Sequence[int]],
    model: FitMethod,
    average_method: Callable[[Sequence[Parameters]], Parameters] = average_model_results,
    periods: bool = True,
    save_run: bool = False,
    rel: bool = False,
    md: dict[Any, Any] | None = None,
) -> Generator[Msg, None, RockingScanResult]:
    """Wrap the ``rocking_scan()`` plan and create a ``block_rw`` and a DAE object.

    This uses the same mechanism as a:py:obj:`genie.waitfor_move`
    by using the global "moving" flag to determine if motors are still moving
    after starting a move.
    This is really just a wrapper around :func:`ibex_bluesky_core.plans.rocking_scan`

    Args:
        block_name: the name of the block to scan.
        start: the starting position of the block.
        stop: the final position of the block.
        num: the number of points to make.
        frames: the number of frames to wait for when scanning.
        rois: a mapping of ROI names to the detector pixels in each ROI.
        model: the fit method to apply to each region.
        average_method: method of averaging the results from the fits of all ROIs.
        periods: whether or not to use software periods.
        save_run: whether or not to save run.
        rel: whether or not to scan around the current position or use absolute positions.
        md: Arbitrary metadata to include in this scan.

    Returns:
        A:py:obj:`RockingScanResult` containing the callbacks for each ROI and the
        averaged fit parameters, which are :py:obj:`None` if any ROI fit failed.

    """
    block = block_rw(
        float,
        block_name=block_name,
        write_config=BlockWriteConfig(use_global_moving_flag=True),
    )
    dae = multi_roi_dae(rois=rois, frames=frames, periods=periods, save_run=save_run)

    return (
        yield from rocking_scan(
            dae=dae,
            block=block,
            start=start,
            stop=stop,
            num=num,
            model=model,
            average_method=average_method,
            periods=periods,
            save_run=save_run,
            rel=rel,
            md=md,
        )
    )


def adaptive_scan(  # ruff:ignore[too-many-arguments, too-many-positional-arguments]
    dae: "SimpleDae",
    block: NamedMovable[float],
    start: float,
    stop: float,
    min_step: float,
    max_step: float,
    target_delta: float,
    *,
    model: FitMethod | None = None,
    periods: bool = True,
    save_run: bool = False,
    rel: bool = False,
    md: dict[Any, Any] | None = None,
) -> Generator[Msg, None, ISISCallbacks]:
    """Scan the DAE against a block using an adaptive scan.

    This will scan coarsely until target_delta occurs, then it will go back and perform finer scans.

    Args:
        dae: the simple DAE object to use.
        block: a movable to move during the scan.
        start: the starting position of the block.
        stop: the final position of the block.
        min_step: smallest step for fine regions.
        max_step: largest step for coarse regions.
        target_delta: desired fractional change in detector signal between steps
        model: the fit method to use.
        periods: whether or not to use software periods.
        save_run: whether or not to save run.
        rel: whether or not to scan around the current position or use absolute positions.
        md: Arbitrary metadata to include in this scan.

    Returns:
        an :obj:`ibex_bluesky_core.callbacks.ISISCallbacks` instance.

    """
    yield from ensure_connected(dae, block)  # type: ignore
    if periods:
        max_periods = yield from bps.rd(dae.max_periods)
        yield from bps.mv(dae.number_of_periods, max_periods)

    yield from call_qt_aware(plt.close, "all")
    _, ax = yield from call_qt_aware(plt.subplots)

    icc = _set_up_fields_and_icc(block, dae, model, periods, save_run, ax)

    additional_md = yield from _get_additional_md(dae, periods=periods, save_run=save_run)

    @icc
    def _inner() -> Generator[Msg, None, None]:
        if rel:
            plan = bp.rel_adaptive_scan
        else:
            plan = bp.adaptive_scan
        yield from plan(
            detectors=[dae],
            target_field=dae.reducer.intensity.name,  # type: ignore
            motor=block,
            start=start,
            stop=stop,
            min_step=min_step,
            max_step=max_step,
            target_delta=target_delta,
            backstep=True,
            md=additional_md | (md or {}),
        )  # type: ignore

    yield from _inner()

    return icc


def motor_scan(  # ruff:ignore[too-many-arguments]
    block_name: str,
    start: float,
    stop: float,
    num: int,
    *,
    frames: int,
    det: int,
    mon: int,
    model: FitMethod | None = None,
    pixel_range: int = 0,
    periods: bool = True,
    save_run: bool = False,
    rel: bool = False,
    md: dict[Any, Any] | None = None,
) -> Generator[Msg, None, ISISCallbacks]:
    """Wrap our ``scan()`` plan and create a ``block_rw`` and a DAE object.

    This uses the same mechanism as a :py:obj:`genie.waitfor_move`,
    by using the global "moving" flag to determine if motors are still moving
    after starting a move.
    This is really just a wrapper around :func:`ibex_bluesky_core.plans.scan`

    Args:
        block_name: the name of the block to scan.
        start: the starting position of the block.
        stop: the final position of the block.
        num: the number of points to make.
        frames: the number of frames to wait for when scanning.
        det: the detector number.
        mon: the monitor number.
        pixel_range: the range of pixels to scan over, using `det` as a centred pixel.
        model: the fit method to use.
        periods: whether or not to use software periods.
        save_run: whether or not to save run.
        rel: whether or not to scan around the current position or use absolute positions.
        md: Arbitrary metadata to include in this scan.

    Returns:
        an :obj:`ibex_bluesky_core.callbacks.ISISCallbacks` instance.

    """
    block = block_rw(
        float,
        block_name=block_name,
        write_config=BlockWriteConfig(use_global_moving_flag=True),
    )
    det_pixels = centred_pixel(det, pixel_range)
    dae = monitor_normalising_dae(
        det_pixels=det_pixels, frames=frames, periods=periods, save_run=save_run, monitor=mon
    )

    return (
        yield from scan(
            dae=dae,
            block=block,
            start=start,
            stop=stop,
            num=num,
            model=model,
            save_run=save_run,
            periods=periods,
            rel=rel,
            md=md,
        )
    )


def motor_adaptive_scan(  # ruff:ignore[too-many-arguments]
    block_name: str,
    start: float,
    stop: float,
    min_step: float,
    max_step: float,
    target_delta: float,
    *,
    frames: int,
    det: int,
    mon: int,
    model: FitMethod | None = None,
    pixel_range: int = 0,
    periods: bool = True,
    save_run: bool = False,
    rel: bool = False,
    md: dict[Any, Any] | None = None,
) -> Generator[Msg, None, ISISCallbacks]:
    """Wrap ``adaptive_scan()`` plan and create a ``block_rw`` and a DAE object.

    This essentially uses the same mechanism as a :py:obj:`genie.waitfor_move`,
    by using the global "moving" flag
    to determine if motors are still moving after starting a move.
    This is really just a wrapper around :func:`ibex_bluesky_core.plans.adaptive_scan`

    Args:
        block_name: the name of the block to scan.
        start: the starting position of the block.
        stop: the final position of the block.
        min_step: smallest step for fine regions.
        max_step: largest step for coarse regions.
        target_delta: desired fractional change in detector signal between steps.
        frames: the number of frames to wait for when scanning.
        det: the detector number.
        mon: the monitor number.
        pixel_range: the range of pixels to scan over, using `det` as a centred pixel.
        model: the fit method to use.
        periods: whether or not to use software periods.
        save_run: whether or not to save run.
        rel: whether or not to scan around the current position or use absolute positions.
        md: Arbitrary metadata to include in this scan.

    Returns:
        an :obj:`ibex_bluesky_core.callbacks.ISISCallbacks` instance.

    """
    block = block_rw(
        float,
        block_name=block_name,
        write_config=BlockWriteConfig(use_global_moving_flag=True),
    )
    det_pixels = centred_pixel(det, pixel_range)
    dae = monitor_normalising_dae(
        det_pixels=det_pixels, frames=frames, periods=periods, save_run=save_run, monitor=mon
    )

    return (
        yield from adaptive_scan(
            dae=dae,
            block=block,
            start=start,
            stop=stop,
            min_step=min_step,
            max_step=max_step,
            target_delta=target_delta,
            model=model,
            save_run=save_run,
            rel=rel,
            md=md,
        )
    )
