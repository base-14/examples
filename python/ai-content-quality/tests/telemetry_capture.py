"""Readers for the telemetry the in-memory collectors in conftest.py hold."""

from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import Histogram, InMemoryMetricReader, Sum

from content_quality.genai_spans import CONTENT_LIMITS, DETAILS_EVENT


class Points:
    """The data points one delta collection holds, by metric name.

    A counter point's count is 1; a histogram point's is its number of measurements.
    """

    def __init__(self, reader: InMemoryMetricReader) -> None:
        self._by_name: dict[str, list[tuple[dict[str, Any], float, int]]] = {}
        data = reader.get_metrics_data()
        if data is None:
            return
        for resource_metrics in data.resource_metrics:
            for scope_metrics in resource_metrics.scope_metrics:
                for metric in scope_metrics.metrics:
                    for point in metric.data.data_points:
                        if isinstance(metric.data, Sum):
                            value, count = float(point.value), 1
                        elif isinstance(metric.data, Histogram):
                            value, count = float(point.sum), int(point.count)
                        else:
                            continue
                        self._by_name.setdefault(metric.name, []).append(
                            (dict(point.attributes), value, count)
                        )

    def of(self, name: str, attrs: Mapping[str, Any] | None = None) -> list[float]:
        """Values of the points for `name` whose attributes include `attrs`."""
        return [value for _, value, _ in self._matching(name, attrs)]

    def count(self, name: str, attrs: Mapping[str, Any] | None = None) -> int:
        """Measurements behind the points for `name` whose attributes include `attrs`."""
        return sum(count for _, _, count in self._matching(name, attrs))

    def attributes(self, name: str) -> list[dict[str, Any]]:
        return [point_attrs for point_attrs, _, _ in self._by_name.get(name, [])]

    def _matching(
        self, name: str, attrs: Mapping[str, Any] | None
    ) -> list[tuple[dict[str, Any], float, int]]:
        wanted = attrs or {}
        return [
            point
            for point in self._by_name.get(name, [])
            if all(point[0].get(k) == v for k, v in wanted.items())
        ]

    def total(self, name: str, attrs: Mapping[str, Any] | None = None) -> float:
        return sum(self.of(name, attrs))


def strings(value: object) -> Iterator[str]:
    """Every string inside structured content."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, Sequence):
        for item in value:
            yield from strings(item)


def content_strings(attributes: Mapping[str, Any] | None) -> list[str]:
    found = attributes or {}
    return [text for key in CONTENT_LIMITS if key in found for text in strings(found[key])]


def details_events(log_exporter: InMemoryLogRecordExporter) -> list[Any]:
    return [
        r.log_record
        for r in log_exporter.get_finished_logs()
        if r.log_record.event_name == DETAILS_EVENT
    ]
