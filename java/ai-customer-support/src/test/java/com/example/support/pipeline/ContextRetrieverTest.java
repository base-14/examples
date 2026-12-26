package com.example.support.pipeline;

import java.util.List;

import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.sdk.metrics.data.HistogramPointData;
import io.opentelemetry.sdk.metrics.data.MetricData;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

import org.springframework.ai.document.Document;
import org.springframework.ai.vectorstore.SearchRequest;
import org.springframework.ai.vectorstore.VectorStore;

import com.example.support.telemetry.ConversationScope;
import com.example.support.telemetry.GenAi;
import com.example.support.telemetry.MetricAssertions;
import com.example.support.telemetry.TestOtel;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

/** Each knowledge base search records gen_ai.retrieval.duration, with error.type when it fails. */
class ContextRetrieverTest {

    private final TestOtel otel = new TestOtel();
    private final ConversationScope conversations = new ConversationScope();

    @AfterEach
    void tearDown() {
        conversations.end();
        otel.close();
    }

    @Test
    void aSearchRecordsTheRetrievalDuration() {
        VectorStore store = mock(VectorStore.class);
        when(store.similaritySearch(any(SearchRequest.class))).thenReturn(List.of(new Document("Returns policy")));

        List<Document> documents = new ContextRetriever(store, conversations, otel.telemetry()).retrieve("returns");

        assertEquals(1, documents.size());
        HistogramPointData point = onlyPoint();
        assertEquals(1L, point.getCount());
        assertEquals("retrieval", point.getAttributes().get(AttributeKey.stringKey(GenAi.OPERATION_NAME)));
        assertNull(point.getAttributes().get(AttributeKey.stringKey(GenAi.ERROR_TYPE)));
    }

    @Test
    void aFailedSearchRecordsTheDurationWithErrorType() {
        VectorStore store = mock(VectorStore.class);
        when(store.similaritySearch(any(SearchRequest.class))).thenThrow(new IllegalStateException("pgvector down"));

        List<Document> documents = new ContextRetriever(store, conversations, otel.telemetry()).retrieve("returns");

        assertTrue(documents.isEmpty(), "retrieval degrades to no context");
        HistogramPointData point = onlyPoint();
        assertEquals("retrieval", point.getAttributes().get(AttributeKey.stringKey(GenAi.OPERATION_NAME)));
        assertEquals("IllegalStateException", point.getAttributes().get(AttributeKey.stringKey(GenAi.ERROR_TYPE)));
    }

    private HistogramPointData onlyPoint() {
        assertTrue(MetricAssertions.metric(otel.metrics(), "gen_ai.client.operation.duration").isEmpty(),
            "retrieval has its own duration metric");
        MetricData duration = MetricAssertions.metric(otel.metrics(), GenAi.RETRIEVAL_DURATION_METRIC)
            .orElseThrow(() -> new AssertionError("gen_ai.retrieval.duration was not recorded"));
        assertEquals("s", duration.getUnit());
        var points = duration.getHistogramData().getPoints();
        assertEquals(1, points.size());
        HistogramPointData point = points.iterator().next();
        assertEquals(GenAi.DURATION_BUCKETS, point.getBoundaries());
        return point;
    }
}
