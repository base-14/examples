package com.example.support.telemetry;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import io.opentelemetry.api.common.Value;

import org.springframework.ai.chat.messages.AssistantMessage;
import org.springframework.ai.chat.messages.Message;
import org.springframework.ai.chat.messages.MessageType;
import org.springframework.ai.chat.messages.ToolResponseMessage;
import org.springframework.ai.chat.model.Generation;

import com.example.support.filter.PiiFilter;

/**
 * Builds the structured {@code gen_ai.input.messages}, {@code gen_ai.output.messages} and
 * {@code gen_ai.system_instructions} values of the inference details event, in the shape of
 * the semconv JSON schemas. Every string in the structure, tool call arguments and responses
 * included, is PII-scrubbed and then capped on its own.
 */
final class MessageContent {

    static final int INPUT_MAX_CHARS = 1000;
    static final int OUTPUT_MAX_CHARS = 2000;
    static final int SYSTEM_MAX_CHARS = 500;

    private static final ObjectMapper JSON = new ObjectMapper();

    private final PiiFilter piiFilter;

    MessageContent(PiiFilter piiFilter) {
        this.piiFilter = piiFilter;
    }

    /** Every non-system message, with its text, tool call and tool response parts. */
    Optional<Value<?>> inputMessages(List<Message> messages) {
        List<Value<?>> result = new ArrayList<>();
        for (Message message : messages) {
            if (message.getMessageType() == MessageType.SYSTEM) {
                continue;
            }
            List<Value<?>> parts = new ArrayList<>();
            if (message instanceof ToolResponseMessage tool) {
                tool.getResponses().forEach(response -> parts.add(toolCallResponse(response)));
            } else {
                addText(parts, message.getText(), INPUT_MAX_CHARS);
            }
            if (message instanceof AssistantMessage assistant) {
                assistant.getToolCalls().forEach(call -> parts.add(toolCall(call, INPUT_MAX_CHARS)));
            }
            if (!parts.isEmpty()) {
                result.add(message(role(message.getMessageType()), parts, null));
            }
        }
        return result.isEmpty() ? Optional.empty() : Optional.of(Value.of(result));
    }

    Optional<Value<?>> systemInstructions(List<Message> messages) {
        List<Value<?>> parts = new ArrayList<>();
        for (Message message : messages) {
            if (message.getMessageType() == MessageType.SYSTEM) {
                addText(parts, message.getText(), SYSTEM_MAX_CHARS);
            }
        }
        return parts.isEmpty() ? Optional.empty() : Optional.of(Value.of(parts));
    }

    /** One assistant message per generation, with its finish reason when the provider gave one. */
    Optional<Value<?>> outputMessages(List<Generation> generations) {
        List<Value<?>> result = new ArrayList<>();
        for (Generation generation : generations) {
            AssistantMessage output = generation.getOutput();
            List<Value<?>> parts = new ArrayList<>();
            addText(parts, output.getText(), OUTPUT_MAX_CHARS);
            output.getToolCalls().forEach(call -> parts.add(toolCall(call, OUTPUT_MAX_CHARS)));
            String finishReason = generation.getMetadata().getFinishReason();
            result.add(message("assistant", parts, finishReason));
        }
        return result.isEmpty() ? Optional.empty() : Optional.of(Value.of(result));
    }

    private static Value<?> message(String role, List<Value<?>> parts, String finishReason) {
        Map<String, Value<?>> message = new LinkedHashMap<>();
        message.put("role", Value.of(role));
        message.put("parts", Value.of(parts));
        if (finishReason != null && !finishReason.isBlank()) {
            message.put("finish_reason", Value.of(finishReason));
        }
        return Value.of(message);
    }

    private void addText(List<Value<?>> parts, String text, int max) {
        if (text == null || text.isBlank()) {
            return;
        }
        Map<String, Value<?>> part = new LinkedHashMap<>();
        part.put("type", Value.of("text"));
        part.put("content", Value.of(clean(text, max)));
        parts.add(Value.of(part));
    }

    private Value<?> toolCall(AssistantMessage.ToolCall call, int max) {
        Map<String, Value<?>> part = new LinkedHashMap<>();
        part.put("type", Value.of("tool_call"));
        putIfPresent(part, "id", call.id());
        putIfPresent(part, "name", call.name());
        part.put("arguments", structured(call.arguments(), max));
        return Value.of(part);
    }

    private Value<?> toolCallResponse(ToolResponseMessage.ToolResponse response) {
        Map<String, Value<?>> part = new LinkedHashMap<>();
        part.put("type", Value.of("tool_call_response"));
        putIfPresent(part, "id", response.id());
        part.put("response", structured(response.responseData(), INPUT_MAX_CHARS));
        return Value.of(part);
    }

    private static void putIfPresent(Map<String, Value<?>> part, String key, String value) {
        if (value != null && !value.isBlank()) {
            part.put(key, Value.of(value));
        }
    }

    /** JSON objects and arrays keep their structure; anything else is recorded as text. */
    private Value<?> structured(String raw, int max) {
        if (raw == null) {
            return Value.empty();
        }
        String trimmed = raw.strip();
        if (trimmed.startsWith("{") || trimmed.startsWith("[")) {
            try {
                return fromJson(JSON.readTree(trimmed), max);
            } catch (JsonProcessingException e) {
                return Value.of(clean(raw, max));
            }
        }
        return Value.of(clean(raw, max));
    }

    private Value<?> fromJson(JsonNode node, int max) {
        if (node.isObject()) {
            Map<String, Value<?>> map = new LinkedHashMap<>();
            node.properties().forEach(entry -> map.put(entry.getKey(), fromJson(entry.getValue(), max)));
            return Value.of(map);
        }
        if (node.isArray()) {
            List<Value<?>> list = new ArrayList<>();
            node.forEach(item -> list.add(fromJson(item, max)));
            return Value.of(list);
        }
        if (node.isTextual()) {
            return Value.of(clean(node.asText(), max));
        }
        if (node.isBoolean()) {
            return Value.of(node.booleanValue());
        }
        if (node.isIntegralNumber()) {
            return Value.of(node.longValue());
        }
        if (node.isNumber()) {
            return Value.of(node.doubleValue());
        }
        return Value.empty();
    }

    private String clean(String text, int max) {
        String scrubbed = piiFilter.scrub(text);
        return scrubbed.length() > max ? scrubbed.substring(0, max) : scrubbed;
    }

    private static String role(MessageType type) {
        return switch (type) {
            case USER -> "user";
            case ASSISTANT -> "assistant";
            case TOOL -> "tool";
            case SYSTEM -> "system";
        };
    }
}
