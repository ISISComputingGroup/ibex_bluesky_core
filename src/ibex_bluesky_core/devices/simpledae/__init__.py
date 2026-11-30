"""High-level bluesky device interface to the DAE for 'typical' measurements."""

import logging
from collections.abc import Mapping, Sequence
from typing import Generic

from bluesky.protocols import Triggerable
from ophyd_async.core import (
    AsyncStageable,
    AsyncStatus,
)
from typing_extensions import TypeVar

from ibex_bluesky_core.devices.dae import Dae
from ibex_bluesky_core.devices.simpledae._controllers import (
    PeriodPerPointController,
    RunPerPointController,
)
from ibex_bluesky_core.devices.simpledae._reducers import (
    INTENSITY_PRECISION,
    VARIANCE_ADDITION,
    DSpacingMappingReducer,
    MonitorNormalizer,
    MultiRegionOfInterestReducer,
    PeriodGoodFramesNormalizer,
    PeriodSpecIntegralsReducer,
    ScalarNormalizer,
    sum_spectra,
    tof_bounded_spectra,
    wavelength_bounded_spectra,
)
from ibex_bluesky_core.devices.simpledae._strategies import (
    Controller,
    ProvidesExtraReadables,
    Reducer,
    Waiter,
)
from ibex_bluesky_core.devices.simpledae._waiters import (
    GoodUahWaiter,
    MEventsWaiter,
    PeriodGoodFramesWaiter,
    SimpleWaiter,
    TimeWaiter,
)
from ibex_bluesky_core.utils import get_pv_prefix

# For backwards compatibility.
# These were removed in https://github.com/ISISComputingGroup/ibex_bluesky_core/issues/136
GoodFramesWaiter = PeriodGoodFramesWaiter
GoodFramesNormalizer = PeriodGoodFramesNormalizer

logger = logging.getLogger(__name__)

__all__ = [
    "INTENSITY_PRECISION",
    "VARIANCE_ADDITION",
    "Controller",
    "DSpacingMappingReducer",
    "GoodFramesNormalizer",
    "GoodFramesWaiter",
    "GoodUahWaiter",
    "MEventsWaiter",
    "MonitorNormalizer",
    "MultiRegionOfInterestReducer",
    "PeriodGoodFramesNormalizer",
    "PeriodGoodFramesWaiter",
    "PeriodPerPointController",
    "PeriodSpecIntegralsReducer",
    "ProvidesExtraReadables",
    "Reducer",
    "RunPerPointController",
    "ScalarNormalizer",
    "SimpleDae",
    "SimpleWaiter",
    "TimeWaiter",
    "Waiter",
    "check_dae_strategies",
    "monitor_normalising_dae",
    "multi_roi_dae",
    "sum_spectra",
    "tof_bounded_spectra",
    "wavelength_bounded_spectra",
]

TController_co = TypeVar("TController_co", bound="Controller", default=Controller, covariant=True)
TWaiter_co = TypeVar("TWaiter_co", bound="Waiter", default=Waiter, covariant=True)
TReducer_co = TypeVar("TReducer_co", bound="Reducer", default=Reducer, covariant=True)


class SimpleDae(Dae, Triggerable, AsyncStageable, Generic[TController_co, TWaiter_co, TReducer_co]):
    """DAE with user-defined strategies for data collection, waiting, and reduction.

    This class should cover many simple DAE use-cases, but for complex use-cases a custom Dae
    subclass may still be required to give maximum flexibility.
    """

    def __init__(
        self,
        *,
        prefix: str,
        name: str = "DAE",
        controller: TController_co,
        waiter: TWaiter_co,
        reducer: TReducer_co,
    ) -> None:
        """DAE with used-defined strategies for data collection, waiting, and reduction.

        See Also:
            :doc:`/devices/dae` user documentation.

        Args:
            prefix: the PV prefix of the instrument being controlled.
            name: A friendly name for this DAE object. Defaults to "DAE".
            controller: A DAE control strategy, defines how the DAE begins and ends data acquisition
                Should implement the :py:obj:`Controller` protocol.
            waiter: A waiting strategy, defines how the DAE waits for an acquisition to be complete
                Should implement the :py:obj:`Waiter` protocol.
            reducer: A data reduction strategy, defines the post-processing on raw DAE data, for
                example normalization or unit conversion.
                Should implement the :py:obj:`Reducer` protocol.

        """
        self.prefix = prefix
        self.controller: TController_co = controller
        self.waiter: TWaiter_co = waiter
        self.reducer: TReducer_co = reducer

        logger.info(
            "created simpledae with prefix=%s, controller=%s, waiter=%s, reducer=%s",
            prefix,
            controller,
            waiter,
            reducer,
        )

        # controller, waiter and reducer may be Devices (but don't necessarily have to be),
        # so can define their own signals. Do __init__ after defining those, so that the signals
        # are connected/named and usable.
        super().__init__(prefix=prefix, name=name)

        # Ask each defined strategy what it's interesting signals are, and ensure those signals are
        # published when the top-level SimpleDae object is read.
        extra_readables = set()
        for strategy in [self.controller, self.waiter, self.reducer]:
            extra_readables.update(strategy.additional_readable_signals(self))
        logger.info("extra readables: %s", list(extra_readables))
        self.add_readables(devices=list(extra_readables))

    @AsyncStatus.wrap
    async def stage(self) -> None:
        """Pre-scan setup.

        The behaviour of this method is defined by :py:obj:`Controller.setup`.
        """
        await self.controller.setup(self)

    @AsyncStatus.wrap
    async def trigger(self) -> None:
        """Take a single measurement, and prepare it for subsequent reading.

        This waits for the acquisition and any defined reduction to be complete, such that
        after this coroutine completes, all relevant data is available via
        :py:obj:`bluesky.protocols.Readable.read`.

        The behaviour of this method is defined by the following method calls (in order):

        - :py:obj:`Controller.start_counting`
        - :py:obj:`Waiter.wait`
        - :py:obj:`Controller.stop_counting`
        - :py:obj:`Reducer.reduce_data`
        """
        await self.controller.start_counting(self)
        await self.waiter.wait(self)
        await self.controller.stop_counting(self)
        await self.reducer.reduce_data(self)

    @AsyncStatus.wrap
    async def unstage(self) -> None:
        """Post-scan teardown.

        The behaviour of this method is defined by :py:obj:`Controller.teardown`.
        """
        await self.controller.teardown(self)


def monitor_normalising_dae(
    *,
    det_pixels: list[int],
    frames: int,
    periods: bool = True,
    monitor: int = 1,
    save_run: bool = False,
) -> SimpleDae:
    """Create a :py:obj:`SimpleDae` which normalises using a monitor and waits for frames.

    This is a shortcut to reduce code in plans used on the majority of instruments that
    normalise using a monitor, wait for a number of frames and optionally use software periods.

    Args:
        det_pixels: list of detector pixel to use for scanning.
        frames: number of frames to wait for.
        periods: whether or not to use software periods.
        monitor: the monitor spectra number.
        save_run: whether or not to save the run of the DAE.

    """
    prefix = get_pv_prefix()

    waiter = PeriodGoodFramesWaiter(frames)

    if periods:
        controller = PeriodPerPointController(save_run=save_run)
    else:
        controller = RunPerPointController(save_run=save_run)

    reducer = MonitorNormalizer(
        prefix=prefix,
        detector_spectra=det_pixels,
        monitor_spectra=[monitor],
    )

    dae: SimpleDae[
        PeriodPerPointController | RunPerPointController, PeriodGoodFramesWaiter, MonitorNormalizer
    ] = SimpleDae(
        prefix=prefix,
        controller=controller,
        waiter=waiter,
        reducer=reducer,
    )

    dae.reducer.intensity.set_name("intensity")
    dae.reducer.intensity_stddev.set_name("intensity_stddev")
    return dae


def multi_roi_dae(
    *,
    rois: Mapping[str, Sequence[int]],
    frames: int,
    periods: bool = True,
    save_run: bool = False,
) -> SimpleDae[
    PeriodPerPointController | RunPerPointController,
    PeriodGoodFramesWaiter,
    MultiRegionOfInterestReducer,
]:
    """Create a :py:obj:`SimpleDae` which sums counts in several ROIs and waits for frames.

    This is a shortcut to reduce code in plans which fit several regions of interest,
    such as :py:obj:`ibex_bluesky_core.plans.rocking_scan`.

    Args:
        rois: a mapping of ROI names to the detector pixels in each ROI. Each ROI's
            signals are named ``roi_<name>`` and ``roi_<name>_err``.
        frames: number of frames to wait for.
        periods: whether or not to use software periods.
        save_run: whether or not to save the run of the DAE.

    """
    controller = (
        PeriodPerPointController(save_run=save_run)
        if periods
        else RunPerPointController(save_run=save_run)
    )
    dae: SimpleDae[
        PeriodPerPointController | RunPerPointController,
        PeriodGoodFramesWaiter,
        MultiRegionOfInterestReducer,
    ] = SimpleDae(
        prefix=get_pv_prefix(),
        controller=controller,
        waiter=PeriodGoodFramesWaiter(frames),
        reducer=MultiRegionOfInterestReducer(detector_spectra_rois=rois),
    )

    for roi_name in rois:
        getattr(dae.reducer, roi_name).set_name(f"roi_{roi_name}")
        getattr(dae.reducer, f"{roi_name}_err").set_name(f"roi_{roi_name}_err")

    return dae


def check_dae_strategies(
    dae: SimpleDae,
    *,
    expected_controller: type[Controller] | None = None,
    expected_waiter: type[Waiter] | None = None,
    expected_reducer: type[Reducer] | None = None,
) -> None:
    """Check that the provided dae instance has appropriate controller/reducer/waiter configured.

    Args:
        dae: The :py:obj:`SimpleDae` instance to check.
        expected_controller: The expected controller type, or :py:obj:`None` to not check.
        expected_waiter: The expected controller type, or :py:obj:`None` to not check.
        expected_reducer: The expected controller type, or :py:obj:`None` to not check.

    """
    if expected_controller is not None and not isinstance(dae.controller, expected_controller):
        raise TypeError(
            f"DAE controller must be of type {expected_controller.__name__}, "
            f"got {dae.controller.__class__.__name__}"
        )

    if expected_waiter is not None and not isinstance(dae.waiter, expected_waiter):
        raise TypeError(
            f"DAE waiter must be of type {expected_waiter.__name__}, "
            f"got {dae.waiter.__class__.__name__}"
        )

    if expected_reducer is not None and not isinstance(dae.reducer, expected_reducer):
        raise TypeError(
            f"DAE reducer must be of type {expected_reducer.__name__}, "
            f"got {dae.reducer.__class__.__name__}"
        )
