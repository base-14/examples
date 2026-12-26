package llm

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"ai-data-analyst/internal/config"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/metric/metricdata"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	"go.opentelemetry.io/otel/trace"
)

// The vectors in _shared/test-vectors describe one chat call each, in terms of
// the span and metrics the call must produce. Every vector is replayed here
// against the in-memory span exporter and a manual metric reader.

type mockResponse struct {
	Content      string `json:"content"`
	InputTokens  int    `json:"input_tokens"`
	OutputTokens int    `json:"output_tokens"`
	Model        string `json:"model"`
	ResponseID   string `json:"response_id"`
	FinishReason string `json:"finish_reason"`
}

func (m mockResponse) response() *GenerateResponse {
	return &GenerateResponse{
		Content:      m.Content,
		Model:        m.Model,
		ResponseID:   m.ResponseID,
		InputTokens:  m.InputTokens,
		OutputTokens: m.OutputTokens,
		FinishReason: m.FinishReason,
	}
}

type expectedSpan struct {
	Name       string         `json:"name"`
	Status     string         `json:"status"`
	Attributes map[string]any `json:"attributes"`
	Events     []struct {
		Name string `json:"name"`
	} `json:"events"`
}

type expectedMetric struct {
	Name  string         `json:"name"`
	Value float64        `json:"value"`
	Attrs map[string]any `json:"attrs"`
}

func testConfig() *config.Config {
	return &config.Config{OllamaBaseURL: "http://localhost:11434"}
}

func loadVector(t *testing.T, name string, into any) {
	t.Helper()
	_, thisFile, _, ok := runtime.Caller(0)
	require.True(t, ok)
	path := filepath.Join(filepath.Dir(thisFile), "..", "..", "..", "..", "_shared", "test-vectors", name)

	data, err := os.ReadFile(path)
	require.NoError(t, err, "test vector %s must be readable", name)
	require.NoError(t, json.Unmarshal(data, into))
}

// providerFor returns a mock that reports the real provider's server address
// and port, so the vector's expectations cover the provider table without
// calling any provider.
func providerFor(t *testing.T, configKey string, resp *GenerateResponse) *mockProvider {
	t.Helper()
	real, err := NewProvider(configKey, testConfig())
	require.NoError(t, err)
	return &mockProvider{
		name:    configKey,
		address: real.ServerAddress(),
		port:    real.ServerPort(),
		resp:    resp,
	}
}

func assertSpanAttributes(t *testing.T, span tracetest.SpanStub, expected map[string]any) {
	t.Helper()
	for key, want := range expected {
		got := requireAttr(t, span, key)
		switch v := want.(type) {
		case string:
			assert.Equal(t, v, got.AsString(), "attribute %s", key)
		case bool:
			assert.Equal(t, v, got.AsBool(), "attribute %s", key)
		case float64:
			if got.Type() == attribute.INT64 {
				assert.Equal(t, int64(v), got.AsInt64(), "attribute %s", key)
			} else {
				assert.InDelta(t, v, got.AsFloat64(), v*0.01+1e-9, "attribute %s", key)
			}
		case []any:
			strs := make([]string, len(v))
			for i, item := range v {
				strs[i] = item.(string)
			}
			assert.Equal(t, strs, got.AsStringSlice(), "attribute %s", key)
		default:
			t.Fatalf("vector attribute %s has unsupported type %T", key, want)
		}
	}
}

func matchesAttrs(point attribute.Set, want map[string]any) bool {
	for key, expected := range want {
		value, ok := point.Value(attribute.Key(key))
		if !ok {
			return false
		}
		switch v := expected.(type) {
		case string:
			if value.AsString() != v {
				return false
			}
		case float64:
			if value.Type() == attribute.INT64 {
				if value.AsInt64() != int64(v) {
					return false
				}
			} else if value.AsFloat64() != v {
				return false
			}
		default:
			return false
		}
	}
	return true
}

// metricTotal sums every point of a counter or histogram whose attributes
// contain want.
func metricTotal(t *testing.T, reader *sdkmetric.ManualReader, name string, want map[string]any) float64 {
	t.Helper()
	total := 0.0
	for _, m := range collectMetrics(t, reader, name) {
		switch data := m.Data.(type) {
		case metricdata.Sum[int64]:
			for _, dp := range data.DataPoints {
				if matchesAttrs(dp.Attributes, want) {
					total += float64(dp.Value)
				}
			}
		case metricdata.Sum[float64]:
			for _, dp := range data.DataPoints {
				if matchesAttrs(dp.Attributes, want) {
					total += dp.Value
				}
			}
		case metricdata.Histogram[float64]:
			for _, dp := range data.DataPoints {
				if matchesAttrs(dp.Attributes, want) {
					total += dp.Sum
				}
			}
		case metricdata.Histogram[int64]:
			for _, dp := range data.DataPoints {
				if matchesAttrs(dp.Attributes, want) {
					total += float64(dp.Sum)
				}
			}
		}
	}
	return total
}

// metricCount counts histogram observations whose attributes contain want.
func metricCount(t *testing.T, reader *sdkmetric.ManualReader, name string, want map[string]any) uint64 {
	t.Helper()
	var count uint64
	for _, m := range collectMetrics(t, reader, name) {
		switch hist := m.Data.(type) {
		case metricdata.Histogram[float64]:
			for _, dp := range hist.DataPoints {
				if matchesAttrs(dp.Attributes, want) {
					count += dp.Count
				}
			}
		case metricdata.Histogram[int64]:
			for _, dp := range hist.DataPoints {
				if matchesAttrs(dp.Attributes, want) {
					count += dp.Count
				}
			}
		}
	}
	return count
}

func collectMetrics(t *testing.T, reader *sdkmetric.ManualReader, name string) []metricdata.Metrics {
	t.Helper()
	var rm metricdata.ResourceMetrics
	require.NoError(t, reader.Collect(context.Background(), &rm))

	var out []metricdata.Metrics
	for _, sm := range rm.ScopeMetrics {
		for _, m := range sm.Metrics {
			if m.Name == name {
				out = append(out, m)
			}
		}
	}
	return out
}

func metricExists(t *testing.T, reader *sdkmetric.ManualReader, name string) bool {
	t.Helper()
	return len(collectMetrics(t, reader, name)) > 0
}

type expectedUsageCounter struct {
	Name    string `json:"name"`
	Records []struct {
		Value float64        `json:"value"`
		Attrs map[string]any `json:"attrs"`
	} `json:"records"`
}

type usagePoint struct {
	value int64
	attrs attribute.Set
}

func counterPoints(t *testing.T, reader *sdkmetric.ManualReader, name string) []usagePoint {
	t.Helper()
	var points []usagePoint
	for _, m := range collectMetrics(t, reader, name) {
		sum, ok := m.Data.(metricdata.Sum[int64])
		require.True(t, ok, "%s is an int64 counter", name)
		assert.True(t, sum.IsMonotonic, "%s is monotonic", name)
		for _, dp := range sum.DataPoints {
			points = append(points, usagePoint{value: dp.Value, attrs: dp.Attributes})
		}
	}
	return points
}

// assertUsageCounters checks that each usage counter holds exactly the data
// points the vector lists, with no error.type and no zero values.
func assertUsageCounters(t *testing.T, reader *sdkmetric.ManualReader, expected []expectedUsageCounter) {
	t.Helper()
	require.NotEmpty(t, expected, "the vector lists expected_usage_counters")
	for _, counter := range expected {
		points := counterPoints(t, reader, counter.Name)
		require.Len(t, points, len(counter.Records), "%s data points", counter.Name)
		for _, record := range counter.Records {
			var matched bool
			for _, p := range points {
				if matchesAttrs(p.attrs, record.Attrs) {
					matched = true
					assert.Equal(t, int64(record.Value), p.value, "%s value for %v", counter.Name, record.Attrs)
				}
			}
			assert.True(t, matched, "%s has a data point with %v", counter.Name, record.Attrs)
		}
		for _, p := range points {
			assert.Positive(t, p.value, "%s takes only positive contributions", counter.Name)
			_, hasError := p.attrs.Value("error.type")
			assert.False(t, hasError, "%s carries no error.type", counter.Name)
		}
	}
}

func TestChatCompletionVector(t *testing.T) {
	var vector struct {
		Input struct {
			Provider    string  `json:"provider"`
			Model       string  `json:"model"`
			Prompt      string  `json:"prompt"`
			System      string  `json:"system"`
			Temperature float64 `json:"temperature"`
			MaxTokens   int     `json:"max_tokens"`
		} `json:"input"`
		MockResponse          mockResponse           `json:"mock_response"`
		ExpectedSpan          expectedSpan           `json:"expected_span"`
		ExpectedUsageCounters []expectedUsageCounter `json:"expected_usage_counters"`
	}
	loadVector(t, "chat-completion.json", &vector)

	primary := providerFor(t, vector.Input.Provider, vector.MockResponse.response())
	client, rec := newTestClient(t, primary, nil)

	resp, err := client.Generate(context.Background(), GenerateRequest{
		Model:       vector.Input.Model,
		System:      vector.Input.System,
		Prompt:      vector.Input.Prompt,
		Temperature: vector.Input.Temperature,
		MaxTokens:   vector.Input.MaxTokens,
	})
	require.NoError(t, err)
	assert.Equal(t, vector.MockResponse.Content, resp.Content)

	span := rec.span(t, vector.ExpectedSpan.Name)
	assert.Equal(t, trace.SpanKindClient, span.SpanKind)
	assert.NotEqual(t, codes.Error, span.Status.Code)
	assertSpanAttributes(t, span, vector.ExpectedSpan.Attributes)
	assert.Empty(t, span.Events, "the inference event needs content capture, which is off by default")

	base := map[string]any{
		"gen_ai.operation.name": "chat",
		"gen_ai.provider.name":  vector.Input.Provider,
		"gen_ai.request.model":  vector.Input.Model,
	}

	assert.Equal(t, float64(vector.MockResponse.InputTokens), metricTotal(t, rec.metrics, "gen_ai.client.inference.operation.input_tokens", base))
	assert.Equal(t, float64(vector.MockResponse.OutputTokens), metricTotal(t, rec.metrics, "gen_ai.client.inference.operation.output_tokens", base))
	assert.Equal(t, uint64(1), metricCount(t, rec.metrics, "gen_ai.client.inference.duration", base))
	assert.False(t, metricExists(t, rec.metrics, "gen_ai.client.token.usage"), "the removed token metric is not emitted")
	assert.False(t, metricExists(t, rec.metrics, "gen_ai.client.operation.duration"), "chat is an inference operation")
	assert.InDelta(t, vector.ExpectedSpan.Attributes["base14.gen_ai.cost_usd"].(float64),
		metricTotal(t, rec.metrics, "base14.gen_ai.cost", base), 1e-9)

	assert.False(t, metricExists(t, rec.metrics, "base14.gen_ai.retry.count"), "no retries on success")
	assert.False(t, metricExists(t, rec.metrics, "base14.gen_ai.fallback.count"), "no fallback on success")
	assert.False(t, metricExists(t, rec.metrics, "base14.gen_ai.error.count"), "no errors on success")

	assertUsageCounters(t, rec.metrics, vector.ExpectedUsageCounters)
}

func TestChatWithRetryVector(t *testing.T) {
	var vector struct {
		Setup struct {
			Provider string `json:"provider"`
			Model    string `json:"model"`
		} `json:"setup"`
		MockBehavior struct {
			Attempt2 mockResponse `json:"attempt_2"`
		} `json:"mock_behavior"`
		ExpectedSpan          expectedSpan           `json:"expected_span"`
		ExpectedMetrics       []expectedMetric       `json:"expected_metrics"`
		ExpectedUsageCounters []expectedUsageCounter `json:"expected_usage_counters"`
	}
	loadVector(t, "chat-with-retry.json", &vector)

	primary := providerFor(t, vector.Setup.Provider, vector.MockBehavior.Attempt2.response())
	primary.failN = 1
	primary.failErr = errors.New("Rate limit")

	client, rec := newTestClient(t, primary, nil)
	resp, err := client.Generate(context.Background(), GenerateRequest{
		Model:  vector.Setup.Model,
		System: "You are helpful.",
		Prompt: "Hello",
	})
	require.NoError(t, err)
	assert.Equal(t, vector.MockBehavior.Attempt2.Content, resp.Content)
	assert.Equal(t, 2, primary.calls)

	span := rec.span(t, vector.ExpectedSpan.Name)
	assert.NotEqual(t, codes.Error, span.Status.Code, "a retry that succeeds stays invisible to the caller")
	assertSpanAttributes(t, span, vector.ExpectedSpan.Attributes)

	retry := vectorMetric(t, vector.ExpectedMetrics, "base14.gen_ai.retry.count")
	// The vector names the error by its Python exception class. This client
	// classifies failures by kind instead, so error.type is asserted against
	// the classifier.
	retryAttrs := map[string]any{
		"gen_ai.provider.name": vector.Setup.Provider,
		"error.type":           "rate_limit",
		"base14.retry.attempt": retry.Attrs["base14.retry.attempt"],
	}
	assert.Equal(t, retry.Value, metricTotal(t, rec.metrics, "base14.gen_ai.retry.count", retryAttrs))

	assert.False(t, metricExists(t, rec.metrics, "base14.gen_ai.fallback.count"), "a successful retry needs no fallback")
	assert.False(t, metricExists(t, rec.metrics, "base14.gen_ai.error.count"), "a successful retry is not an error")

	assertUsageCounters(t, rec.metrics, vector.ExpectedUsageCounters)
}

func TestChatWithFallbackVector(t *testing.T) {
	var vector struct {
		Setup struct {
			PrimaryProvider  string `json:"primary_provider"`
			PrimaryModel     string `json:"primary_model"`
			FallbackProvider string `json:"fallback_provider"`
			FallbackModel    string `json:"fallback_model"`
		} `json:"setup"`
		MockBehavior struct {
			Fallback mockResponse `json:"fallback"`
		} `json:"mock_behavior"`
		ExpectedSpans         []expectedSpan         `json:"expected_spans"`
		ExpectedMetrics       []expectedMetric       `json:"expected_metrics"`
		ExpectedUsageCounters []expectedUsageCounter `json:"expected_usage_counters"`
	}
	loadVector(t, "chat-with-fallback.json", &vector)

	primary := providerFor(t, vector.Setup.PrimaryProvider, nil)
	primary.failN = 10
	primary.failErr = errors.New("Service unavailable")
	fallback := providerFor(t, vector.Setup.FallbackProvider, vector.MockBehavior.Fallback.response())

	client, rec := newTestClient(t, primary, fallback)
	client.FallbackModel = vector.Setup.FallbackModel

	ctx, parent := client.Tracer.Start(context.Background(), "pipeline ask")
	resp, err := client.Generate(ctx, GenerateRequest{
		Model:  vector.Setup.PrimaryModel,
		System: "You are helpful.",
		Prompt: "Hello",
	})
	parent.End()

	require.NoError(t, err)
	assert.Equal(t, vector.MockBehavior.Fallback.Content, resp.Content)
	assert.Equal(t, 3, primary.calls, "the primary is retried to exhaustion before the switch")
	assert.Equal(t, 1, fallback.calls)

	primarySpan := rec.span(t, vector.ExpectedSpans[0].Name)
	assert.Equal(t, codes.Error, primarySpan.Status.Code)
	assert.Equal(t, vector.ExpectedSpans[0].Attributes["gen_ai.provider.name"],
		requireAttr(t, primarySpan, "gen_ai.provider.name").AsString())
	assert.Equal(t, "unknown_error", requireAttr(t, primarySpan, "error.type").AsString())

	fallbackSpan := rec.span(t, vector.ExpectedSpans[1].Name)
	assert.NotEqual(t, codes.Error, fallbackSpan.Status.Code)
	assertSpanAttributes(t, fallbackSpan, vector.ExpectedSpans[1].Attributes)

	parentSpan := rec.span(t, "pipeline ask")
	assert.NotEqual(t, codes.Error, parentSpan.Status.Code, "a recovered call leaves the caller healthy")
	assert.True(t, requireAttr(t, parentSpan, "gen_ai.fallback.triggered").AsBool())

	var found bool
	for _, e := range parentSpan.Events {
		if e.Name != "provider_fallback" {
			continue
		}
		found = true
		attrs := map[string]string{}
		for _, kv := range e.Attributes {
			attrs[string(kv.Key)] = kv.Value.AsString()
		}
		assert.Equal(t, vector.Setup.PrimaryProvider, attrs["gen_ai.provider.name"])
		assert.Equal(t, vector.Setup.FallbackProvider, attrs["base14.gen_ai.fallback.provider"])
	}
	assert.True(t, found, "the calling span carries a provider_fallback event")

	retry := vectorMetric(t, vector.ExpectedMetrics, "base14.gen_ai.retry.count")
	assert.Equal(t, retry.Value, metricTotal(t, rec.metrics, "base14.gen_ai.retry.count", nil),
		"the attempt that exhausts the budget is not counted as a retry")

	fallbackMetric := vectorMetric(t, vector.ExpectedMetrics, "base14.gen_ai.fallback.count")
	assert.Equal(t, fallbackMetric.Value, metricTotal(t, rec.metrics, "base14.gen_ai.fallback.count", map[string]any{
		"gen_ai.provider.name":            vector.Setup.PrimaryProvider,
		"base14.gen_ai.fallback.provider": vector.Setup.FallbackProvider,
	}))

	errorMetric := vectorMetric(t, vector.ExpectedMetrics, "base14.gen_ai.error.count")
	assert.Equal(t, errorMetric.Value, metricTotal(t, rec.metrics, "base14.gen_ai.error.count", map[string]any{
		"gen_ai.provider.name": vector.Setup.PrimaryProvider,
	}))

	fallbackModel := map[string]any{"gen_ai.request.model": vector.Setup.FallbackModel}
	assert.Equal(t, float64(vector.MockBehavior.Fallback.InputTokens),
		metricTotal(t, rec.metrics, "gen_ai.client.inference.operation.input_tokens", fallbackModel))
	assert.Equal(t, float64(vector.MockBehavior.Fallback.OutputTokens),
		metricTotal(t, rec.metrics, "gen_ai.client.inference.operation.output_tokens", fallbackModel))
	assert.Greater(t, metricTotal(t, rec.metrics, "base14.gen_ai.cost", fallbackModel), 0.0)
	assert.Equal(t, 0.0, metricTotal(t, rec.metrics, "base14.gen_ai.cost",
		map[string]any{"gen_ai.request.model": vector.Setup.PrimaryModel}),
		"the failed primary records no cost")

	failedPrimary := map[string]any{
		"gen_ai.provider.name": vector.Setup.PrimaryProvider,
		"gen_ai.request.model": vector.Setup.PrimaryModel,
		"error.type":           "unknown_error",
	}
	for _, name := range []string{
		"gen_ai.client.inference.operation.input_tokens",
		"gen_ai.client.inference.operation.output_tokens",
		"gen_ai.client.inference.duration",
	} {
		assert.Equal(t, uint64(1), metricCount(t, rec.metrics, name, failedPrimary),
			"the failed primary records %s once with error.type", name)
	}
	assert.Equal(t, 0.0, metricTotal(t, rec.metrics, "gen_ai.client.inference.operation.input_tokens", failedPrimary),
		"the failed primary received no usage, so its tokens are zero")

	assertUsageCounters(t, rec.metrics, vector.ExpectedUsageCounters)
}

func TestChatFailedVector(t *testing.T) {
	var vector struct {
		Setup struct {
			Provider string `json:"provider"`
			Model    string `json:"model"`
		} `json:"setup"`
		ExpectedError struct {
			Raised bool `json:"raised"`
		} `json:"expected_error"`
		ExpectedSpan    expectedSpan `json:"expected_span"`
		ExpectedMetrics []struct {
			expectedMetric
			EveryRecord *struct {
				Value *float64       `json:"value"`
				Attrs map[string]any `json:"attrs"`
			} `json:"every_record"`
		} `json:"expected_metrics"`
		ExpectedUsageCounters []expectedUsageCounter `json:"expected_usage_counters"`
		NotExpected           []struct {
			Metric string `json:"metric"`
		} `json:"not_expected"`
	}
	loadVector(t, "chat-failed.json", &vector)

	primary := providerFor(t, vector.Setup.Provider, nil)
	primary.failN = 10
	primary.failErr = errors.New("Service unavailable")

	client, rec := newTestClient(t, primary, nil)
	client.CaptureContent = true
	_, err := client.Generate(context.Background(), GenerateRequest{
		Model:  vector.Setup.Model,
		System: "You are helpful.",
		Prompt: "Hello",
	})
	require.True(t, vector.ExpectedError.Raised)
	require.Error(t, err)
	assert.Equal(t, 3, primary.calls)

	// The vector names the error by its Python exception class. This client
	// classifies failures by kind, and "Service unavailable" is unknown_error.
	const errorType = "unknown_error"
	span := rec.span(t, vector.ExpectedSpan.Name)
	assert.Equal(t, codes.Error, span.Status.Code)
	for key, want := range vector.ExpectedSpan.Attributes {
		if key == "error.type" {
			assert.Equal(t, errorType, requireAttr(t, span, key).AsString())
			continue
		}
		assertSpanAttributes(t, span, map[string]any{key: want})
	}

	var details map[string]any
	for _, e := range span.Events {
		if e.Name == vector.ExpectedSpan.Events[0].Name {
			details = eventAttrs(e)
		}
	}
	require.NotNil(t, details, "content capture is on, so the details event is recorded")
	assert.Equal(t, errorType, details["error.type"])
	assert.Contains(t, details, "gen_ai.input.messages")
	assert.NotContains(t, details, "gen_ai.output.messages", "a failed call has no output")

	for _, m := range vector.ExpectedMetrics {
		if m.EveryRecord == nil {
			continue
		}
		want := map[string]any{}
		for key, value := range m.EveryRecord.Attrs {
			want[key] = value
		}
		want["error.type"] = errorType
		total := metricCount(t, rec.metrics, m.Name, nil)
		require.Positive(t, total, "%s is recorded for the failed call", m.Name)
		assert.Equal(t, total, metricCount(t, rec.metrics, m.Name, want),
			"every %s record carries the vector attributes and error.type", m.Name)
		if m.EveryRecord.Value != nil {
			assert.Equal(t, *m.EveryRecord.Value, metricTotal(t, rec.metrics, m.Name, want), m.Name)
		} else {
			assert.Positive(t, metricTotal(t, rec.metrics, m.Name, want), m.Name)
		}
	}

	counters := make([]expectedMetric, 0, len(vector.ExpectedMetrics))
	for _, m := range vector.ExpectedMetrics {
		counters = append(counters, m.expectedMetric)
	}
	retry := vectorMetric(t, counters, "base14.gen_ai.retry.count")
	assert.Equal(t, retry.Value, metricTotal(t, rec.metrics, "base14.gen_ai.retry.count", nil))
	errorCount := vectorMetric(t, counters, "base14.gen_ai.error.count")
	assert.Equal(t, errorCount.Value, metricTotal(t, rec.metrics, "base14.gen_ai.error.count",
		map[string]any{"gen_ai.provider.name": vector.Setup.Provider, "error.type": errorType}))

	for _, n := range vector.NotExpected {
		assert.False(t, metricExists(t, rec.metrics, n.Metric), "%s is not recorded", n.Metric)
	}
	assertUsageCounters(t, rec.metrics, vector.ExpectedUsageCounters)
}

func TestChatZeroOutputTokensVector(t *testing.T) {
	var vector struct {
		Input struct {
			Provider    string  `json:"provider"`
			Model       string  `json:"model"`
			Prompt      string  `json:"prompt"`
			System      string  `json:"system"`
			Temperature float64 `json:"temperature"`
			MaxTokens   int     `json:"max_tokens"`
		} `json:"input"`
		MockResponse    mockResponse `json:"mock_response"`
		ExpectedSpan    expectedSpan `json:"expected_span"`
		ExpectedMetrics []struct {
			Name    string `json:"name"`
			Records []struct {
				Value float64        `json:"value"`
				Attrs map[string]any `json:"attrs"`
			} `json:"records"`
		} `json:"expected_metrics"`
		ExpectedUsageCounters []expectedUsageCounter `json:"expected_usage_counters"`
	}
	loadVector(t, "chat-zero-output-tokens.json", &vector)

	primary := providerFor(t, vector.Input.Provider, vector.MockResponse.response())
	client, rec := newTestClient(t, primary, nil)
	_, err := client.Generate(context.Background(), GenerateRequest{
		Model:       vector.Input.Model,
		System:      vector.Input.System,
		Prompt:      vector.Input.Prompt,
		Temperature: vector.Input.Temperature,
		MaxTokens:   vector.Input.MaxTokens,
	})
	require.NoError(t, err)

	span := rec.span(t, vector.ExpectedSpan.Name)
	assert.NotEqual(t, codes.Error, span.Status.Code)
	assertSpanAttributes(t, span, vector.ExpectedSpan.Attributes)

	for _, m := range vector.ExpectedMetrics {
		for _, record := range m.Records {
			assert.Equal(t, uint64(1), metricCount(t, rec.metrics, m.Name, record.Attrs), m.Name)
			assert.Equal(t, record.Value, metricTotal(t, rec.metrics, m.Name, record.Attrs), m.Name)
		}
	}
	assertUsageCounters(t, rec.metrics, vector.ExpectedUsageCounters)
}

func vectorMetric(t *testing.T, metrics []expectedMetric, name string) expectedMetric {
	t.Helper()
	for _, m := range metrics {
		if m.Name == name {
			return m
		}
	}
	t.Fatalf("vector has no expectation for metric %q", name)
	return expectedMetric{}
}
