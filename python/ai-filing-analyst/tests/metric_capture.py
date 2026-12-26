from typing import Any

from opentelemetry import metrics
from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader


_reader: InMemoryMetricReader | None = None
_delta_reader: InMemoryMetricReader | None = None


def captured_metrics() -> InMemoryMetricReader:
    """The process-wide meter provider, set once. The example's instruments are created on the
    global proxy meter at import, so they reach this provider however early they were made."""
    global _reader, _delta_reader
    if _reader is None:
        _reader = InMemoryMetricReader()
        _delta_reader = InMemoryMetricReader(
            preferred_temporality={
                Counter: AggregationTemporality.DELTA,
                Histogram: AggregationTemporality.DELTA,
            }
        )
        metrics.set_meter_provider(MeterProvider(metric_readers=[_reader, _delta_reader]))
    return _reader


def delta_points() -> dict[str, list[Any]]:
    """The data points recorded since the last call, by metric name. Reading resets them, so a
    test that reads once at its start and once at its end sees only its own points."""
    captured_metrics()
    assert _delta_reader is not None
    data = _delta_reader.get_metrics_data()
    points: dict[str, list[Any]] = {}
    for resource in data.resource_metrics if data else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                points.setdefault(metric.name, []).extend(metric.data.data_points)
    return points


def total(reader: InMemoryMetricReader, name: str, **attributes: Any) -> float:
    """The cumulative sum, or histogram count, of `name` over the points whose attributes
    include `attributes`."""
    data = reader.get_metrics_data()
    found = 0.0
    for resource in data.resource_metrics if data else []:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name != name:
                    continue
                for point in metric.data.data_points:
                    if attributes.items() <= dict(point.attributes or {}).items():
                        found += getattr(point, "value", None) or getattr(point, "count", 0)
    return found
