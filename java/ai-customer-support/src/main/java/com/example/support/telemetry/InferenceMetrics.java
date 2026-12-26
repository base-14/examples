package com.example.support.telemetry;

import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.metrics.DoubleHistogram;
import io.opentelemetry.api.metrics.LongCounter;
import io.opentelemetry.api.metrics.LongHistogram;
import io.opentelemetry.api.metrics.Meter;

/**
 * The inference metrics this app writes for each model call: duration, the token
 * histograms and the usage counters from {@code _shared/llm-gateway-contract.yaml}.
 * Spring AI records its own {@code gen_ai.client.token.usage} beside these.
 */
public final class InferenceMetrics {

    private static final AttributeKey<String> ERROR_TYPE = AttributeKey.stringKey(GenAi.ERROR_TYPE);
    private static final AttributeKey<String> TOKEN_MODALITY = AttributeKey.stringKey(GenAi.TOKEN_MODALITY);

    private final DoubleHistogram duration;
    private final LongHistogram inputTokens;
    private final LongHistogram outputTokens;
    private final LongCounter usageInputTokens;
    private final LongCounter usageOutputTokens;

    public InferenceMetrics(Meter meter) {
        this.duration = meter.histogramBuilder(GenAi.INFERENCE_DURATION_METRIC)
            .setUnit("s")
            .setDescription("End-to-end duration of an inference call")
            .setExplicitBucketBoundariesAdvice(GenAi.DURATION_BUCKETS)
            .build();
        this.inputTokens = meter.histogramBuilder(GenAi.INFERENCE_INPUT_TOKENS_METRIC)
            .ofLongs()
            .setUnit("{token}")
            .setDescription("Input tokens per inference call; 0 when no response was received or it had no usage")
            .setExplicitBucketBoundariesAdvice(GenAi.TOKEN_BUCKETS)
            .build();
        this.outputTokens = meter.histogramBuilder(GenAi.INFERENCE_OUTPUT_TOKENS_METRIC)
            .ofLongs()
            .setUnit("{token}")
            .setDescription("Output tokens per inference call; 0 when no response was received or it had no usage")
            .setExplicitBucketBoundariesAdvice(GenAi.TOKEN_BUCKETS)
            .build();
        this.usageInputTokens = meter.counterBuilder(GenAi.USAGE_INPUT_TOKENS_METRIC)
            .setUnit("{token}")
            .setDescription("Input tokens used, including cached tokens")
            .build();
        this.usageOutputTokens = meter.counterBuilder(GenAi.USAGE_OUTPUT_TOKENS_METRIC)
            .setUnit("{token}")
            .setDescription("Output tokens used, including reasoning tokens")
            .build();
    }

    /**
     * Records a call that returned a response. Pass 0 for a count the provider did not
     * report: the histograms record it, the usage counters take only positive counts.
     * Providers report totals with no modality breakdown, so the counters carry
     * {@code gen_ai.token.modality=unknown}.
     */
    public void recordResponse(Attributes call, double seconds, long input, long output) {
        duration.record(seconds, call);
        inputTokens.record(input, call);
        outputTokens.record(output, call);

        Attributes usage = call.toBuilder().put(TOKEN_MODALITY, GenAi.UNKNOWN_MODALITY).build();
        if (input > 0) {
            usageInputTokens.add(input, usage);
        }
        if (output > 0) {
            usageOutputTokens.add(output, usage);
        }
    }

    /** Records a call that failed with no response: duration and zero token counts, with error.type. */
    public void recordFailure(Attributes call, double seconds, String errorType) {
        Attributes failed = call.toBuilder().put(ERROR_TYPE, errorType).build();
        duration.record(seconds, failed);
        inputTokens.record(0, failed);
        outputTokens.record(0, failed);
    }
}
