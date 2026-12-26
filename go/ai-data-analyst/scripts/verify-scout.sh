#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${API_URL:-http://localhost:8080}"
COLLECTOR_HEALTH="${COLLECTOR_HEALTH_URL:-http://localhost:13133}"
PASS=0
FAIL=0
WARN=0

green()  { printf "\033[32m%s\033[0m" "$1"; }
red()    { printf "\033[31m%s\033[0m" "$1"; }
cyan()   { printf "\033[36m%s\033[0m" "$1"; }
yellow() { printf "\033[33m%s\033[0m" "$1"; }
dim()    { printf "\033[90m%s\033[0m" "$1"; }

check() {
  local label="$1" expected="$2" actual="$3"
  if [ "$actual" = "$expected" ]; then
    echo "  $(green "PASS") ${label}"
    PASS=$((PASS + 1))
  else
    echo "  $(red "FAIL") ${label} (expected ${expected}, got ${actual})"
    FAIL=$((FAIL + 1))
  fi
}

check_log() {
  local label="$1" pattern="$2" file="$3"
  if grep -q "$pattern" "$file" 2>/dev/null; then
    echo "  $(green "PASS") ${label}"
    PASS=$((PASS + 1))
  else
    echo "  $(red "FAIL") ${label} - pattern not found: ${pattern}"
    FAIL=$((FAIL + 1))
  fi
}

warn_log() {
  local label="$1" pattern="$2" file="$3"
  if grep -q "$pattern" "$file" 2>/dev/null; then
    echo "  $(green "PASS") ${label}"
    PASS=$((PASS + 1))
  else
    echo "  $(yellow "WARN") ${label} - pattern not found: ${pattern}"
    WARN=$((WARN + 1))
  fi
}

echo ""
echo "$(cyan "=============================================")"
echo "$(cyan "  Telemetry Verification - Base14 Scout")"
echo "$(cyan "  AI Data Analyst")"
echo "$(cyan "=============================================")"

# Prerequisites
echo ""
echo "$(cyan "=== 1. Prerequisites ===")"
echo ""

if [ -n "${COLLECTOR_LOG:-}" ]; then
  echo "  $(dim "Reading a saved log, skipping the live health checks")"
  SKIP_LOG_CHECK=0
else
  echo "  $(dim "Checking app health...")"
  APP_STATUS=$(curl -s -o /dev/null -w "%{http_code}" "${BASE_URL}/api/health" 2>/dev/null || echo "000")
  check "App is healthy (${BASE_URL}/api/health)" "200" "$APP_STATUS"

  if [ "$APP_STATUS" != "200" ]; then
    echo ""
    echo "  $(red "App is not running. Start it with: docker compose up -d")"
    exit 1
  fi

  echo "  $(dim "Checking OTel Collector health...")"
  COLLECTOR_STATUS=$(curl -s -o /dev/null -w "%{http_code}" "${COLLECTOR_HEALTH}" 2>/dev/null || echo "000")
  check "Collector is healthy (${COLLECTOR_HEALTH})" "200" "$COLLECTOR_STATUS"

  if [ "$COLLECTOR_STATUS" != "200" ]; then
    echo ""
    echo "  $(yellow "WARN: Collector not reachable - telemetry log verification will be skipped")"
    SKIP_LOG_CHECK=1
  else
    SKIP_LOG_CHECK=0
  fi
fi

# Generate telemetry
if [ "${SKIP_REQUESTS:-}" != "1" ] && [ -z "${COLLECTOR_LOG:-}" ]; then
  echo ""
  echo "$(cyan "=== 2. Running Data Analyst Pipeline ===")"
  echo ""

  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  QUESTIONS_FILE="${SCRIPT_DIR}/../data/sample-questions.txt"

  if [ -f "$QUESTIONS_FILE" ]; then
    count=0
    while IFS= read -r question && [ $count -lt 3 ]; do
      [ -z "$question" ] && continue
      echo "  $(dim "Asking: ${question}")"
      curl -s -o /dev/null -X POST "${BASE_URL}/api/ask" \
        -H "Content-Type: application/json" \
        -d "{\"question\":\"${question}\"}" || true
      count=$((count + 1))
    done < "$QUESTIONS_FILE"
    echo "  $(green "sent") ${count} questions"
  else
    echo "  $(dim "Asking sample questions...")"
    curl -s -o /dev/null -X POST "${BASE_URL}/api/ask" \
      -H "Content-Type: application/json" \
      -d '{"question":"Top 5 countries by GDP growth in 2023"}' || true
    curl -s -o /dev/null -X POST "${BASE_URL}/api/ask" \
      -H "Content-Type: application/json" \
      -d '{"question":"Compare life expectancy between Japan and Nigeria"}' || true
    echo "  $(green "sent") 2 questions"
  fi

  # Hit GET endpoints for HTTP span coverage
  echo "  $(dim "Hitting GET endpoints...")"
  curl -s -o /dev/null "${BASE_URL}/api/schema" || true
  curl -s -o /dev/null "${BASE_URL}/api/indicators" || true
  curl -s -o /dev/null "${BASE_URL}/api/history" || true
  echo "  $(green "sent") 3 GET requests"

  # Trigger error cases
  echo "  $(dim "Triggering error spans...")"
  curl -s -o /dev/null -X POST "${BASE_URL}/api/ask" \
    -H "Content-Type: application/json" \
    -d '{"question":""}' || true
  echo "  $(green "sent") empty question (400)"

  echo ""
  echo "  $(dim "Waiting 30s for batch export to collector...")"
  sleep 30
fi

# Verify collector logs
if [ "${SKIP_LOG_CHECK:-0}" = "0" ]; then
  echo ""
  echo "$(cyan "=== 3. Collector Debug Log Verification ===")"
  echo "$(dim "    Checking last 15 minutes of collector logs")"
  echo ""

  LOGS_FILE="${COLLECTOR_LOG:-}"
  CLEANUP_LOGS=0
  if [ -z "$LOGS_FILE" ]; then
    LOGS_FILE=$(mktemp /tmp/otel-logs-XXXXXX.txt)
    CLEANUP_LOGS=1
    docker compose logs otel-collector --since=15m --no-log-prefix >"$LOGS_FILE" 2>/dev/null || true
  fi

  if [ ! -s "$LOGS_FILE" ]; then
    echo "  $(yellow "WARN: Could not read collector logs")"
    [ "$CLEANUP_LOGS" = "1" ] && rm -f "$LOGS_FILE"
  else
    # HTTP Spans
    echo "  $(dim "--- HTTP Spans ---")"
    check_log "Span: POST /api/ask"                 "POST /api/ask"           "$LOGS_FILE"
    check_log "Span: GET /api/schema"               "GET /api/schema"         "$LOGS_FILE"
    check_log "Span: GET /api/indicators"           "GET /api/indicators"     "$LOGS_FILE"
    warn_log  "Attr: http.request.method"           "http.request.method"     "$LOGS_FILE"
    warn_log  "Attr: http.response.status_code"     "http.response.status_code" "$LOGS_FILE"
    warn_log  "Attr: url.scheme"                    "url.scheme"              "$LOGS_FILE"

    # HTTP Metrics
    echo "  $(dim "--- HTTP Metrics ---")"
    warn_log  "Metric: http.server.request.duration"    "http.server.request.duration"    "$LOGS_FILE"
    warn_log  "Metric: http.server.request.body.size"   "http.server.request.body.size"   "$LOGS_FILE"
    warn_log  "Metric: http.server.response.body.size"  "http.server.response.body.size"  "$LOGS_FILE"

    # Database Spans
    echo "  $(dim "--- Database Spans ---")"
    check_log "Span: data_analyst SELECT"           "data_analyst SELECT"     "$LOGS_FILE"
    check_log "Span: data_analyst SET"              "data_analyst SET"        "$LOGS_FILE"
    check_log "Span: data_analyst INSERT"           "data_analyst INSERT"     "$LOGS_FILE"
    warn_log  "Span: pool.acquire"                  "pool.acquire"            "$LOGS_FILE"
    warn_log  "Attr: db.system (postgresql)"        "db.system"               "$LOGS_FILE"
    warn_log  "Attr: db.name"                       "db.name"                 "$LOGS_FILE"

    # GenAI Spans
    echo "  $(dim "--- GenAI Spans ---")"
    check_log "Span: chat {model}"                  "Name *: chat "           "$LOGS_FILE"
    check_log "Span kind: Client on chat spans"     "Kind *: Client"          "$LOGS_FILE"
    check_log "Span: output_guardrails"             "Name *: output_guardrails" "$LOGS_FILE"

    # Required GenAI Span Attributes
    echo "  $(dim "--- Required GenAI Span Attributes ---")"
    warn_log  "Attr: gen_ai.operation.name"         "gen_ai.operation.name"   "$LOGS_FILE"
    warn_log  "Attr: gen_ai.provider.name"          "gen_ai.provider.name"    "$LOGS_FILE"
    warn_log  "Attr: gen_ai.request.model"          "gen_ai.request.model"    "$LOGS_FILE"

    # Recommended GenAI Span Attributes
    echo "  $(dim "--- Recommended GenAI Span Attributes ---")"
    warn_log  "Attr: server.address"                "server.address"          "$LOGS_FILE"
    warn_log  "Attr: server.port"                   "server.port"             "$LOGS_FILE"
    warn_log  "Attr: gen_ai.request.temperature"    "gen_ai.request.temperature" "$LOGS_FILE"
    warn_log  "Attr: gen_ai.request.max_tokens"     "gen_ai.request.max_tokens"  "$LOGS_FILE"
    warn_log  "Attr: gen_ai.response.model"         "gen_ai.response.model"   "$LOGS_FILE"
    warn_log  "Attr: gen_ai.usage.input_tokens"     "gen_ai.usage.input_tokens"  "$LOGS_FILE"
    warn_log  "Attr: gen_ai.usage.output_tokens"    "gen_ai.usage.output_tokens" "$LOGS_FILE"
    warn_log  "Attr: gen_ai.response.finish_reasons" "gen_ai.response.finish_reasons" "$LOGS_FILE"
    warn_log  "Attr: base14.gen_ai.cost_usd"        "base14.gen_ai.cost_usd"  "$LOGS_FILE"

    # Pipeline stage spans
    echo "  $(dim "--- Pipeline Stage Spans ---")"
    warn_log  "Stage span: generate"                "Str(generate)"           "$LOGS_FILE"
    warn_log  "Stage span: explain"                 "Str(explain)"            "$LOGS_FILE"
    warn_log  "Stage span: parse"                   "Str(parse)"              "$LOGS_FILE"
    warn_log  "Stage span: validate"                "Str(validate)"           "$LOGS_FILE"
    warn_log  "Stage span: execute"                 "Str(execute)"            "$LOGS_FILE"

    # Span Events
    # The inference event only appears when content capture is switched on, so
    # its absence is expected here. The two removed message events must be gone.
    echo "  $(dim "--- Span Events ---")"
    EVENTS_CLEAN=1
    for role in user assistant; do
      if grep -q "gen_ai.${role}.message" "$LOGS_FILE" 2>/dev/null; then
        echo "  $(red "FAIL") Removed per-message event still emitted for role: ${role}"
        FAIL=$((FAIL + 1))
        EVENTS_CLEAN=0
      fi
    done
    if [ "$EVENTS_CLEAN" = "1" ]; then
      echo "  $(green "PASS") The removed per-message events are absent"
      PASS=$((PASS + 1))
    fi
    check_log "Event: gen_ai.evaluation.result"     "gen_ai.evaluation.result" "$LOGS_FILE"
    warn_log  "Attr: gen_ai.evaluation.name"        "gen_ai.evaluation.name"  "$LOGS_FILE"
    warn_log  "Attr: gen_ai.evaluation.score.label" "gen_ai.evaluation.score.label" "$LOGS_FILE"

    # Error telemetry
    echo "  $(dim "--- Error Telemetry ---")"
    check_log "Attr: error.type (on error spans)"   "error.type"              "$LOGS_FILE"
    check_log "Status: ERROR on 4xx HTTP spans"     "Status code *: Error"    "$LOGS_FILE"

    # Metrics
    echo "  $(dim "--- Metrics ---")"
    warn_log  "Metric: gen_ai.client.inference.operation.input_tokens"  "gen_ai.client.inference.operation.input_tokens"  "$LOGS_FILE"
    warn_log  "Metric: gen_ai.client.inference.operation.output_tokens" "gen_ai.client.inference.operation.output_tokens" "$LOGS_FILE"
    warn_log  "Metric: gen_ai.client.inference.duration"  "gen_ai.client.inference.duration"  "$LOGS_FILE"
    warn_log  "Metric: gen_ai.client.inference.usage.input_tokens"  "gen_ai.client.inference.usage.input_tokens"  "$LOGS_FILE"
    warn_log  "Metric: gen_ai.client.inference.usage.output_tokens" "gen_ai.client.inference.usage.output_tokens" "$LOGS_FILE"
    warn_log  "Attr: gen_ai.token.modality (on usage counters)"     "gen_ai.token.modality"                       "$LOGS_FILE"
    warn_log  "Metric: base14.gen_ai.cost"               "Name: base14.gen_ai.cost"         "$LOGS_FILE"
    warn_log  "Metric: base14.gen_ai.retry.count"        "base14.gen_ai.retry.count"        "$LOGS_FILE"
    warn_log  "Metric: base14.gen_ai.fallback.count"     "base14.gen_ai.fallback.count"     "$LOGS_FILE"
    warn_log  "Metric: base14.gen_ai.error.count"        "base14.gen_ai.error.count"        "$LOGS_FILE"
    echo "  $(dim "(cache_read and reasoning counters appear only when the provider reports those counts)")"
    METRICS_CLEAN=1
    for metric in gen_ai.client.token.usage gen_ai.client.operation.duration \
      gen_ai.client.operation.time_to_first_chunk gen_ai.client.operation.time_per_output_chunk \
      gen_ai.invoke_workflow.duration; do
      if grep -q "$metric" "$LOGS_FILE" 2>/dev/null; then
        echo "  $(red "FAIL") Replaced metric still emitted: ${metric}"
        FAIL=$((FAIL + 1))
        METRICS_CLEAN=0
      fi
    done
    if [ "$METRICS_CLEAN" = "1" ]; then
      echo "  $(green "PASS") The replaced GenAI metric names are absent"
      PASS=$((PASS + 1))
    fi

    # Domain Metrics
    echo "  $(dim "--- Domain Metrics ---")"
    warn_log  "Metric: base14.nlsql.question.duration"  "base14.nlsql.question.duration"  "$LOGS_FILE"
    warn_log  "Metric: base14.nlsql.sql.valid"          "base14.nlsql.sql.valid"          "$LOGS_FILE"
    warn_log  "Metric: base14.nlsql.query.rows"         "base14.nlsql.query.rows"         "$LOGS_FILE"
    warn_log  "Metric: base14.nlsql.query.execution_time" "base14.nlsql.query.execution_time" "$LOGS_FILE"
    warn_log  "Metric: base14.nlsql.confidence"         "base14.nlsql.confidence"         "$LOGS_FILE"

    # Resource Attributes
    echo "  $(dim "--- Resource Attributes ---")"
    warn_log  "Resource: service.name"              "service.name"            "$LOGS_FILE"
    warn_log  "Resource: deployment.environment.name"    "deployment.environment.name"  "$LOGS_FILE"

    [ "$CLEANUP_LOGS" = "1" ] && rm -f "$LOGS_FILE"
  fi
fi

# Dashboard checklist
echo ""
echo "$(cyan "=== 4. Scout Dashboard Checklist ===")"
echo "$(dim "    Open Base14 Scout and verify these manually:")"
echo ""
echo "  $(cyan "Trace Explorer:")"
echo "    [ ] Root HTTP span (POST /api/ask) parents the full pipeline"
echo "    [ ] Pipeline traces show nested spans: parse → generate → output_guardrails → execute → explain"
echo "    [ ] Each chat span has a base14.nlsql.stage attribute (generate / explain)"
echo "    [ ] Database spans (data_analyst SELECT/SET/INSERT) nested under execute stage"
echo "    [ ] generate spans use the capable model (LLM_MODEL_CAPABLE)"
echo "    [ ] explain spans use the fast model (LLM_MODEL_FAST)"
echo "    [ ] output_guardrails span carries one gen_ai.evaluation.result event per check"
echo "    [ ] gen_ai.usage.input_tokens, output_tokens and base14.gen_ai.cost_usd on each chat span"
echo "    [ ] 400 responses show an ERROR status on the HTTP span"
echo ""
echo "  $(cyan "HTTP Dashboard:")"
echo "    [ ] http.server.request.duration shows p50/p99 latency"
echo "    [ ] Request breakdown by method + route (POST /api/ask, GET /api/schema, etc.)"
echo "    [ ] Response status code distribution"
echo ""
echo "  $(cyan "Database Dashboard:")"
echo "    [ ] SQL operation breakdown (SELECT, SET, INSERT)"
echo "    [ ] Query execution time visible"
echo "    [ ] pool.acquire spans show connection pool behavior"
echo ""
echo "  $(cyan "Cost & Token Dashboard:")"
echo "    [ ] Total Cost is non-zero for priced models and 0 for local Ollama models"
echo "    [ ] Token Usage shows input vs output breakdown by model"
echo "    [ ] Cost broken down by base14.nlsql.stage (generate / explain)"
echo ""
echo "  $(cyan "Query Health Dashboard:")"
echo "    [ ] base14.nlsql.confidence visible"
echo "    [ ] base14.nlsql.query.rows visible"
echo "    [ ] base14.nlsql.query.execution_time visible"
echo "    [ ] Pipeline stage durations visible"
echo ""

# Summary
TOTAL=$((PASS + FAIL + WARN))
echo "$(cyan "=== Summary ===")"
echo ""
if [ "$FAIL" -eq 0 ] && [ "$WARN" -eq 0 ]; then
  echo "  $(green "All ${TOTAL} checks passed")"
elif [ "$FAIL" -eq 0 ]; then
  echo "  $(green "${PASS} passed"), $(yellow "${WARN} warnings") (may need longer batch interval)"
else
  echo "  $(green "${PASS} passed"), $(red "${FAIL} failed"), $(yellow "${WARN} warnings")"
fi
echo ""
