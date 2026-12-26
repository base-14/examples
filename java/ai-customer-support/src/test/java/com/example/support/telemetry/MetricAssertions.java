package com.example.support.telemetry;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;

import com.fasterxml.jackson.databind.JsonNode;

import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.sdk.metrics.data.HistogramPointData;
import io.opentelemetry.sdk.metrics.data.LongPointData;
import io.opentelemetry.sdk.metrics.data.MetricData;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.junit.jupiter.api.Assertions.fail;

/** Assertions on exported metrics against the shapes in {@code _shared/test-vectors}. */
public final class MetricAssertions {

    private MetricAssertions() {
    }

    public static Optional<MetricData> metric(List<MetricData> metrics, String name) {
        return metrics.stream().filter(metric -> metric.getName().equals(name)).findFirst();
    }

    /**
     * Each {@code expected_usage_counters} entry is the complete set of data points its counter
     * holds: an empty records list means no data point. Every point is a monotonic sum with a
     * positive value and no error.type.
     */
    public static void assertUsageCounters(List<MetricData> metrics, JsonNode vector) {
        JsonNode expectations = vector.get("expected_usage_counters");
        assertTrue(expectations != null && expectations.size() > 0, "vector has expected_usage_counters");
        for (JsonNode expected : expectations) {
            String name = expected.get("name").asText();
            List<LongPointData> points = metric(metrics, name)
                .map(data -> {
                    assertTrue(data.getLongSumData().isMonotonic(), name + " is a monotonic counter");
                    assertEquals("{token}", data.getUnit(), name + " unit");
                    return List.copyOf(data.getLongSumData().getPoints());
                })
                .orElse(List.of());

            JsonNode records = expected.get("records");
            assertEquals(records.size(), points.size(), name + " data points");
            List<LongPointData> unmatched = new ArrayList<>(points);
            for (JsonNode record : records) {
                LongPointData match = unmatched.stream()
                    .filter(point -> attributesMatch(point.getAttributes(), record.get("attrs")))
                    .findFirst()
                    .orElseThrow(() -> new AssertionError(name + " has no point with " + record.get("attrs")));
                assertEquals(record.get("value").asLong(), match.getValue(), name + " value");
                unmatched.remove(match);
            }
            for (LongPointData point : points) {
                assertTrue(point.getValue() > 0, name + " records only positive counts");
                assertNull(point.getAttributes().get(AttributeKey.stringKey(GenAi.ERROR_TYPE)),
                    name + " carries no error.type");
            }
        }
    }

    /** Every recorded value of a token histogram matches the vector's records list. */
    public static void assertTokenHistogram(List<MetricData> metrics, JsonNode expected) {
        String name = expected.get("name").asText();
        MetricData data = metric(metrics, name).orElseThrow(() -> new AssertionError(name + " was not recorded"));
        assertEquals("{token}", data.getUnit(), name + " unit");
        List<HistogramPointData> points = List.copyOf(data.getHistogramData().getPoints());
        for (HistogramPointData point : points) {
            assertEquals(GenAi.TOKEN_BUCKETS.stream().map(Long::doubleValue).toList(), point.getBoundaries(),
                name + " buckets");
        }
        if (expected.has("records")) {
            assertEquals(expected.get("records").size(), points.size(), name + " attribute sets");
            for (JsonNode record : expected.get("records")) {
                HistogramPointData point = points.stream()
                    .filter(candidate -> attributesMatch(candidate.getAttributes(), record.get("attrs")))
                    .findFirst()
                    .orElseThrow(() -> new AssertionError(name + " has no point with " + record.get("attrs")));
                assertEquals(1, point.getCount(), name + " records once");
                assertEquals(record.get("value").asDouble(), point.getSum(), name + " value");
            }
        }
        if (expected.has("every_record")) {
            JsonNode every = expected.get("every_record");
            assertTrue(!points.isEmpty(), name + " has records");
            for (HistogramPointData point : points) {
                if (!attributesMatch(point.getAttributes(), every.get("attrs"))) {
                    fail(name + " point " + point.getAttributes() + " does not carry " + every.get("attrs"));
                }
                if (every.has("value")) {
                    assertEquals(every.get("value").asDouble() * point.getCount(), point.getSum(), name + " value");
                }
            }
        }
    }

    public static JsonNode expectedMetric(JsonNode vector, String name) {
        for (JsonNode expected : vector.get("expected_metrics")) {
            if (expected.get("name").asText().equals(name)) {
                return expected;
            }
        }
        throw new AssertionError("Vector has no expected metric " + name);
    }

    /** Matches on the attributes given; other attributes may be present. */
    public static boolean attributesMatch(Attributes actual, JsonNode expected) {
        for (Map.Entry<String, JsonNode> entry : expected.properties()) {
            Object value = actual.asMap().entrySet().stream()
                .filter(attribute -> attribute.getKey().getKey().equals(entry.getKey()))
                .map(Map.Entry::getValue)
                .findFirst()
                .orElse(null);
            if (value == null || !String.valueOf(value).equals(entry.getValue().asText())) {
                return false;
            }
        }
        return true;
    }
}
