"""Version 7: v6 with marine warnings coloured by kind and compared with the previous issuance.

Marine warnings that are not cancellations are drawn here
(preview_marine_v7): each area in the colour of its strongest warning, every
warning named beside the map. The image URL carries only telegrams, so the
previous issuance travels as telegrams too: when the URL holds marine warnings
of different report times, the latest issuance is drawn and the latest older
one is used only to mark what changed. Without it, or when the difference
does not fit, the map shows no difference; only a current issuance that
cannot be a map becomes v5's text summary.

Everything else is v6's image, drawn by v6 (the same bytes): other reports,
marine cancellations, the Nankai topic and anything v6 refuses. The logo, the
reserved corner and the w1 encoding are v6's as well.
"""

from datetime import UTC, datetime

import azarashi
from azarashi.reports import dcr

from image_service import preview_wide_layout as layout
from image_service import render as base
from image_service import render_v6 as v6
from image_service.preview_diagnostics import Decision, error_reasons, unique_reasons
from image_service.preview_marine_v7 import draw_marine
from shirasu.images.nankai import is_nankai_entry


def verify_assets():
    return v6.verify_assets()


def verify_webp_encoder():
    return v6.verify_webp_encoder()


def _decode(records):
    """Marine telegrams as (current, previous) issuances, or None for v6.

    None leaves the records to v6, which also raises v6's errors for them.
    """
    if not 1 <= len(records) <= 32 or any(is_nankai_entry(entry) for entry in records):
        return None
    reports = []
    for entry in records:
        if not isinstance(entry, tuple) or len(entry) != 2:
            return None
        nmea, milliseconds = entry
        if type(milliseconds) is not int:
            return None
        try:
            report = azarashi.decode(nmea, timestamp=datetime.fromtimestamp(milliseconds / 1000, UTC))
        except Exception:  # noqa: BLE001 - v6 decodes the same records and reports its own error
            return None
        if type(report) is not dcr.Marine or report.information_type_no not in (0, 1):
            return None
        reports.append(report)
    issuances = {}
    for report in reports:
        issuances.setdefault(report.report_time, []).append(report)
    times = sorted(issuances, reverse=True)
    current = tuple(issuances[times[0]])
    previous = tuple(issuances[times[1]]) if len(times) > 1 else ()
    key = lambda report: (report.report_classification_no, report.information_type_no)  # noqa: E731
    if any(key(report) != key(current[0]) for report in current) or any(
        report.report_classification_no != current[0].report_classification_no for report in previous
    ):
        return None
    if previous and any(report.information_type_no != previous[0].information_type_no for report in previous):
        return None
    return current, previous


def _render(records, *, cancel_reference, finish, fallback):
    records = tuple(records)
    if cancel_reference is not None:
        return fallback(records, cancel_reference=cancel_reference)
    with base._LOCK:
        verify_assets()
        base._reset_assembly()
        try:
            issuances = _decode(records)
        finally:
            base._reset_assembly()
        if issuances is None:
            return fallback(records)
        current, previous = issuances
        fig = None
        try:
            with v6._reserved():
                fig = layout.figure()
                decision, reasons = None, ()
                # With the difference, then the current issuance alone, then
                # (as v5) the text summary: never a partial map.
                for compared in (previous, ()) if previous else ((),):
                    phase = 'render'
                    try:
                        draw_marine(fig, current, compared)
                        phase = 'layout'
                        layout.context_names(fig)
                        layout.validate(fig)
                    except ValueError as error:
                        fig.clear()
                        reasons = unique_reasons((*reasons, *error_reasons(error, stage=phase)))
                        continue
                    # A map without the difference keeps the reason it was left out.
                    decision = Decision('map', reasons)
                    break
                if decision is None:
                    layout.summary(fig, current)
                    decision = Decision('summary', reasons)
                    layout.validate(fig)
                return finish(fig, 'Marine', decision)
        finally:
            if fig is not None:
                fig.clear()
            base._reset_assembly()


def render(records, *, cancel_reference=None):
    return _render(records, cancel_reference=cancel_reference, finish=v6._finish, fallback=v6.render)


def render_webp(records, *, cancel_reference=None):
    """The same image in the frozen w1 profile, as v6 encodes it."""
    verify_webp_encoder()
    return _render(records, cancel_reference=cancel_reference, finish=v6._finish_webp, fallback=v6.render_webp)
