package com.example.support.telemetry;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import com.fasterxml.jackson.databind.JsonNode;

import io.micrometer.observation.Observation;
import io.micrometer.observation.ObservationHandler;
import io.micrometer.observation.ObservationRegistry;
import io.micrometer.tracing.Tracer;
import io.micrometer.tracing.handler.DefaultTracingObservationHandler;
import io.micrometer.tracing.otel.bridge.OtelCurrentTraceContext;
import io.micrometer.tracing.otel.bridge.OtelTracer;
import io.opentelemetry.api.common.AttributeKey;
import io.opentelemetry.api.common.KeyValue;
import io.opentelemetry.api.common.Value;
import io.opentelemetry.api.trace.SpanKind;
import io.opentelemetry.api.trace.StatusCode;
import io.opentelemetry.sdk.metrics.data.MetricData;
import io.opentelemetry.sdk.trace.data.EventData;
import io.opentelemetry.sdk.trace.data.SpanData;

import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;

import org.springframework.ai.chat.messages.AssistantMessage;
import org.springframework.ai.chat.messages.Message;
import org.springframework.ai.chat.messages.SystemMessage;
import org.springframework.ai.chat.messages.ToolResponseMessage;
import org.springframework.ai.chat.messages.UserMessage;
import org.springframework.ai.chat.metadata.ChatGenerationMetadata;
import org.springframework.ai.chat.metadata.ChatResponseMetadata;
import org.springframework.ai.chat.metadata.DefaultUsage;
import org.springframework.ai.chat.model.ChatResponse;
import org.springframework.ai.chat.model.Generation;
import org.springframework.ai.chat.observation.ChatModelObservationContext;
import org.springframework.ai.chat.observation.ChatModelObservationDocumentation;
import org.springframework.ai.chat.observation.DefaultChatModelObservationConvention;
import org.springframework.ai.chat.prompt.ChatOptions;
import org.springframework.ai.chat.prompt.Prompt;

import com.example.support.filter.PiiFilter;
import com.example.support.llm.Pricing;
import com.example.support.llm.Providers;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * Drives Spring AI's chat observation with a stubbed response and asserts the span the
 * SDK exports against {@code _shared/test-vectors/chat-completion.json}.
 */
class GenAiChatSpanVectorTest {

    private static final JsonNode VECTOR = TestVectors.load("chat-completion.json");

    private final TestOtel otel = new TestOtel();

    @AfterEach
    void tearDown() {
        otel.close();
    }

    @Test
    void chatCompletionMatchesTheVector() {
        runObservation(false);

        JsonNode expected = VECTOR.get("expected_span");
        JsonNode attrs = expected.get("attributes");
        SpanData span = onlySpan();

        assertEquals(expected.get("name").asText(), span.getName());
        assertEquals(SpanKind.CLIENT, span.getKind());
        assertEquals(attrs.get("gen_ai.operation.name").asText(), string(span, "gen_ai.operation.name"));
        assertEquals(attrs.get("gen_ai.provider.name").asText(), string(span, "gen_ai.provider.name"));
        assertEquals(attrs.get("gen_ai.request.model").asText(), string(span, "gen_ai.request.model"));
        assertEquals(attrs.get("gen_ai.response.model").asText(), string(span, "gen_ai.response.model"));
        assertEquals(attrs.get("gen_ai.response.id").asText(), string(span, "gen_ai.response.id"));
        assertEquals(String.valueOf(attrs.get("gen_ai.request.temperature").asDouble()),
            string(span, "gen_ai.request.temperature"));
        assertEquals(String.valueOf(attrs.get("gen_ai.request.max_tokens").asInt()),
            string(span, "gen_ai.request.max_tokens"));
        assertEquals(attrs.get("server.address").asText(), string(span, "server.address"));
        assertEquals(attrs.get("server.port").asLong(),
            span.getAttributes().get(AttributeKey.longKey("server.port")));
        assertEquals(attrs.get("gen_ai.usage.input_tokens").asLong(),
            span.getAttributes().get(AttributeKey.longKey("gen_ai.usage.input_tokens")));
        assertEquals(attrs.get("gen_ai.usage.output_tokens").asLong(),
            span.getAttributes().get(AttributeKey.longKey("gen_ai.usage.output_tokens")));
        assertEquals(List.of(attrs.get("gen_ai.response.finish_reasons").get(0).asText()),
            span.getAttributes().get(AttributeKey.stringArrayKey("gen_ai.response.finish_reasons")));
        assertEquals(attrs.get("base14.gen_ai.cost_usd").asDouble(),
            span.getAttributes().get(AttributeKey.doubleKey("base14.gen_ai.cost_usd")), 1e-9);

        assertNotNull(span.getAttributes().get(AttributeKey.stringKey("gen_ai.agent.name")));
        assertFalse(span.getAttributes().asMap().keySet().stream()
            .anyMatch(key -> key.getKey().equals("gen_ai.system")));
    }

    @Test
    void costCounterMatchesTheVector() {
        runObservation(false);

        MetricData cost = otel.metrics().stream()
            .filter(metric -> metric.getName().equals("base14.gen_ai.cost"))
            .findFirst()
            .orElseThrow(() -> new AssertionError("base14.gen_ai.cost was not recorded"));

        double recorded = cost.getDoubleSumData().getPoints().iterator().next().getValue();
        assertEquals(VECTOR.get("expected_span").get("attributes").get("base14.gen_ai.cost_usd").asDouble(),
            recorded, 1e-9);
    }

    @Test
    void contentEventIsAbsentByDefault() {
        runObservation(false);
        assertTrue(onlySpan().getEvents().isEmpty());
    }

    @Test
    void contentEventCarriesStructuredMessagesWhenCaptureIsOn() {
        runObservation(true);

        List<EventData> events = onlySpan().getEvents();
        assertEquals(1, events.size());
        EventData event = events.getFirst();
        assertEquals("gen_ai.client.inference.operation.details", event.getName());
        assertCallIdentity(event);
        assertNull(event.getAttributes().get(AttributeKey.stringKey("error.type")));

        JsonNode input = VECTOR.get("input");
        JsonNode mock = VECTOR.get("mock_response");
        assertEquals(
            List.of(Map.of("role", "user", "parts", List.of(textPart(input.get("prompt").asText())))),
            structured(event, "gen_ai.input.messages"));
        assertEquals(List.of(textPart(input.get("system").asText())),
            structured(event, "gen_ai.system_instructions"));
        assertEquals(
            List.of(Map.of(
                "role", "assistant",
                "parts", List.of(textPart(mock.get("content").asText())),
                "finish_reason", mock.get("finish_reason").asText())),
            structured(event, "gen_ai.output.messages"));
    }

    @Test
    void theContentEventOnAFailedCallCarriesErrorTypeAndInputsAndNoOutput() {
        runObservation(registryWith(handler(true)), new RuntimeException("Service unavailable"));

        EventData event = onlySpan().getEvents().stream()
            .filter(candidate -> candidate.getName().equals("gen_ai.client.inference.operation.details"))
            .findFirst()
            .orElseThrow(() -> new AssertionError("no inference details event on the failed call"));
        assertCallIdentity(event);
        assertEquals("RuntimeException", event.getAttributes().get(AttributeKey.stringKey("error.type")));
        assertEquals(
            List.of(Map.of("role", "user", "parts", List.of(textPart(VECTOR.get("input").get("prompt").asText())))),
            structured(event, "gen_ai.input.messages"));
        assertEquals(List.of(textPart(VECTOR.get("input").get("system").asText())),
            structured(event, "gen_ai.system_instructions"));
        assertNull(event.getAttributes().get(AttributeKey.valueKey("gen_ai.output.messages")));
    }

    @Test
    void theFailedCallWithCaptureOffHasNoContent() {
        runObservation(registryWith(handler(false)), new RuntimeException("Service unavailable"));

        SpanData span = onlySpan();
        assertTrue(span.getEvents().stream()
            .noneMatch(event -> event.getName().equals("gen_ai.client.inference.operation.details")));
        assertTrue(span.getAttributes().asMap().keySet().stream()
            .noneMatch(key -> key.getKey().startsWith("gen_ai.input")
                || key.getKey().startsWith("gen_ai.output")
                || key.getKey().equals("gen_ai.system_instructions")));
    }

    @Test
    void everyStringInNestedContentIsScrubbedAndCappedOnItsOwn() {
        String email = "jane.doe@example.com";
        String longText = "a".repeat(1500);
        List<Message> messages = List.of(
            new SystemMessage("Reach ops at " + email + " " + "s".repeat(800)),
            new UserMessage("I am " + email + ". " + longText),
            AssistantMessage.builder()
                .content("")
                .toolCalls(List.of(new AssistantMessage.ToolCall("call_1", "function", "getOrderStatus",
                    "{\"email\": \"" + email + "\", \"notes\": [\"call 555-123-4567\", \"" + longText + "\"],"
                        + " \"limit\": 5, \"urgent\": true}")))
                .build(),
            ToolResponseMessage.builder()
                .responses(List.of(new ToolResponseMessage.ToolResponse("call_1", "getOrderStatus",
                    "{\"order\": {\"ssn\": \"123-45-6789\", \"status\": \"shipped\"}}")))
                .build());
        AssistantMessage reply = AssistantMessage.builder()
            .content("Mailed " + email + " " + "o".repeat(2500))
            .toolCalls(List.of(new AssistantMessage.ToolCall("call_2", "function", "getProduct",
                "{\"query\": \"" + email + "\"}")))
            .build();
        ChatResponse response = new ChatResponse(List.of(new Generation(reply,
            ChatGenerationMetadata.builder().finishReason("tool_calls").build())));

        runObservation(registryWith(handler(true)), messages, response, null);

        EventData event = onlySpan().getEvents().getFirst();
        Object input = structured(event, "gen_ai.input.messages");
        Object system = structured(event, "gen_ai.system_instructions");
        Object output = structured(event, "gen_ai.output.messages");

        List<String> strings = new ArrayList<>();
        collectStrings(List.of(input, system, output), strings);
        assertTrue(strings.stream().noneMatch(text -> text.contains(email)), "no email survives: " + strings);
        assertTrue(strings.stream().noneMatch(text -> text.contains("123-45-6789")), "no SSN survives");
        assertTrue(strings.stream().noneMatch(text -> text.contains("555-123-4567")), "no phone survives");

        List<?> inputMessages = (List<?>) input;
        assertEquals(3, inputMessages.size(), "user, assistant and tool messages; system is separate");
        Map<?, ?> user = (Map<?, ?>) inputMessages.get(0);
        assertEquals("user", user.get("role"));
        assertEquals(MessageContent.INPUT_MAX_CHARS, content(user).length());

        Map<?, ?> toolCall = part((Map<?, ?>) inputMessages.get(1));
        assertEquals("tool_call", toolCall.get("type"));
        assertEquals("call_1", toolCall.get("id"));
        assertEquals("getOrderStatus", toolCall.get("name"));
        Map<?, ?> arguments = (Map<?, ?>) toolCall.get("arguments");
        assertEquals("[REDACTED]", arguments.get("email"));
        assertEquals(5L, arguments.get("limit"));
        assertEquals(Boolean.TRUE, arguments.get("urgent"));
        List<?> notes = (List<?>) arguments.get("notes");
        assertEquals("call [REDACTED]", notes.get(0));
        assertEquals(MessageContent.INPUT_MAX_CHARS, ((String) notes.get(1)).length());

        Map<?, ?> toolMessage = (Map<?, ?>) inputMessages.get(2);
        assertEquals("tool", toolMessage.get("role"));
        Map<?, ?> toolResponse = part(toolMessage);
        assertEquals("tool_call_response", toolResponse.get("type"));
        assertEquals("call_1", toolResponse.get("id"));
        assertEquals(Map.of("order", Map.of("ssn", "[REDACTED]", "status", "shipped")), toolResponse.get("response"));

        String systemText = (String) ((Map<?, ?>) ((List<?>) system).getFirst()).get("content");
        assertEquals(MessageContent.SYSTEM_MAX_CHARS, systemText.length());

        Map<?, ?> assistant = (Map<?, ?>) ((List<?>) output).getFirst();
        assertEquals("tool_calls", assistant.get("finish_reason"));
        assertEquals(MessageContent.OUTPUT_MAX_CHARS, content(assistant).length());
        Map<?, ?> outputCall = (Map<?, ?>) ((List<?>) assistant.get("parts")).get(1);
        assertEquals(Map.of("query", "[REDACTED]"), outputCall.get("arguments"));
    }

    @Test
    void bootsDefaultTracingHandlerDoesNotOpenASecondSpan() {
        // Boot puts tracing handlers in a first-matching composite. This handler is ordered
        // first, so it claims the chat context and the default handler never sees it.
        ObservationRegistry registry = registryWith(
            new ObservationHandler.FirstMatchingCompositeObservationHandler(
                handler(false),
                new DefaultTracingObservationHandler(micrometerTracer())));

        runObservation(registry, null);

        assertEquals(1, otel.spans().size(), "exactly one chat span per LLM call");
        assertEquals(SpanKind.CLIENT, otel.spans().getFirst().getKind());
    }

    @Test
    void aFailedCallIsErrorAndTheNextOneIsNot() {
        ObservationRegistry registry = registryWith(handler(false));

        runObservation(registry, new RuntimeException("Service unavailable"));
        runObservation(registry, null);

        List<SpanData> spans = otel.spans();
        assertEquals(2, spans.size());

        SpanData failed = spans.getFirst();
        assertEquals(StatusCode.ERROR, failed.getStatus().getStatusCode());
        assertEquals("RuntimeException", string(failed, "error.type"));

        SpanData succeeded = spans.get(1);
        assertEquals(StatusCode.OK, succeeded.getStatus().getStatusCode());
        assertNull(succeeded.getAttributes().get(AttributeKey.stringKey("error.type")));
    }

    private void runObservation(boolean captureContent) {
        runObservation(registryWith(handler(captureContent)), null);
    }

    private void runObservation(ObservationRegistry registry, Throwable error) {
        JsonNode input = VECTOR.get("input");
        List<Message> messages = List.of(
            new SystemMessage(input.get("system").asText()),
            new UserMessage(input.get("prompt").asText()));
        runObservation(registry, messages, chatResponse(VECTOR.get("mock_response")), error);
    }

    private void runObservation(ObservationRegistry registry, List<Message> messages, ChatResponse response,
                                Throwable error) {
        JsonNode input = VECTOR.get("input");
        Prompt prompt = new Prompt(messages, ChatOptions.builder()
            .model(input.get("model").asText())
            .temperature(input.get("temperature").asDouble())
            .maxTokens(input.get("max_tokens").asInt())
            .build());

        ChatModelObservationContext context = ChatModelObservationContext.builder()
            .prompt(prompt)
            .provider(input.get("provider").asText())
            .build();

        Observation observation = ChatModelObservationDocumentation.CHAT_MODEL_OPERATION
            .observation(new GenAiChatObservationConvention(), new DefaultChatModelObservationConvention(),
                () -> context, registry)
            .start();
        if (error != null) {
            observation.error(error);
        } else {
            context.setResponse(response);
        }
        observation.stop();
    }

    private GenAiTracingObservationHandler handler(boolean captureContent) {
        return new GenAiTracingObservationHandler(
            micrometerTracer(),
            otel.telemetry(),
            new Pricing(),
            new Providers("http://localhost:11434"),
            new ConversationScope(),
            new PiiFilter(),
            captureContent);
    }

    private Tracer micrometerTracer() {
        return new OtelTracer(otel.sdk().getTracer("test"), new OtelCurrentTraceContext(), event -> { });
    }

    private static ObservationRegistry registryWith(ObservationHandler<?>... handlers) {
        ObservationRegistry registry = ObservationRegistry.create();
        for (ObservationHandler<?> handler : handlers) {
            registry.observationConfig().observationHandler(handler);
        }
        return registry;
    }

    private static ChatResponse chatResponse(JsonNode mock) {
        Generation generation = new Generation(
            new AssistantMessage(mock.get("content").asText()),
            ChatGenerationMetadata.builder().finishReason(mock.get("finish_reason").asText()).build());
        return new ChatResponse(List.of(generation), ChatResponseMetadata.builder()
            .id(mock.get("response_id").asText())
            .model(mock.get("model").asText())
            .usage(new DefaultUsage(mock.get("input_tokens").asInt(), mock.get("output_tokens").asInt()))
            .build());
    }

    private static void assertCallIdentity(EventData event) {
        JsonNode attrs = VECTOR.get("expected_span").get("attributes");
        assertEquals(attrs.get("gen_ai.operation.name").asText(),
            event.getAttributes().get(AttributeKey.stringKey("gen_ai.operation.name")));
        assertEquals(attrs.get("gen_ai.provider.name").asText(),
            event.getAttributes().get(AttributeKey.stringKey("gen_ai.provider.name")));
        assertEquals(attrs.get("gen_ai.request.model").asText(),
            event.getAttributes().get(AttributeKey.stringKey("gen_ai.request.model")));
    }

    private static Map<String, Object> textPart(String content) {
        return Map.of("type", "text", "content", content);
    }

    private static Map<?, ?> part(Map<?, ?> message) {
        return (Map<?, ?>) ((List<?>) message.get("parts")).getFirst();
    }

    private static String content(Map<?, ?> message) {
        return (String) part(message).get("content");
    }

    /** The event attribute as plain maps, lists and scalars, so it compares with equals. */
    private static Object structured(EventData event, String key) {
        Value<?> value = event.getAttributes().get(AttributeKey.valueKey(key));
        assertNotNull(value, key + " is a structured value on the event");
        return plain(value);
    }

    private static Object plain(Value<?> value) {
        return switch (value.getType()) {
            case ARRAY -> ((List<?>) value.getValue()).stream().map(item -> plain((Value<?>) item)).toList();
            case KEY_VALUE_LIST -> {
                Map<String, Object> map = new LinkedHashMap<>();
                for (Object entry : (List<?>) value.getValue()) {
                    KeyValue keyValue = (KeyValue) entry;
                    map.put(keyValue.getKey(), plain(keyValue.getValue()));
                }
                yield map;
            }
            case EMPTY -> "";
            default -> value.getValue();
        };
    }

    private static void collectStrings(Object node, List<String> strings) {
        if (node instanceof String text) {
            strings.add(text);
        } else if (node instanceof List<?> list) {
            list.forEach(item -> collectStrings(item, strings));
        } else if (node instanceof Map<?, ?> map) {
            map.values().forEach(item -> collectStrings(item, strings));
        }
    }

    private SpanData onlySpan() {
        List<SpanData> spans = otel.spans();
        assertEquals(1, spans.size(), "exactly one chat span per LLM call");
        return spans.getFirst();
    }

    private static String string(SpanData span, String key) {
        return span.getAttributes().get(AttributeKey.stringKey(key));
    }
}
