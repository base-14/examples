package llm

import (
	"regexp"
	"strings"
)

type piiPattern struct {
	pattern     *regexp.Regexp
	replacement string
}

var piiPatterns = []piiPattern{
	{regexp.MustCompile(`\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b`), "[EMAIL]"},
	{regexp.MustCompile(`\b\d(?:[ -]?\d){12,15}\b`), "[CARD]"},
	{ipv4Pattern, "[IP]"},
	{regexp.MustCompile(`(?:\+?\d{1,3}[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b`), "[PHONE]"},
}

// ipv4Pattern matches dotted quads with every octet in 0-255. Matches that sit
// inside a longer dotted number, such as a five-part version string, are kept
// as they are by replaceIPv4.
var ipv4Pattern = regexp.MustCompile(`\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b`)

func isDigit(b byte) bool { return b >= '0' && b <= '9' }

func replaceIPv4(text, replacement string) string {
	var out strings.Builder
	last := 0
	for _, loc := range ipv4Pattern.FindAllStringIndex(text, -1) {
		start, end := loc[0], loc[1]
		partOfLongerNumber := (start >= 2 && text[start-1] == '.' && isDigit(text[start-2])) ||
			(end+1 < len(text) && text[end] == '.' && isDigit(text[end+1]))
		if partOfLongerNumber {
			continue
		}
		out.WriteString(text[last:start])
		out.WriteString(replacement)
		last = end
	}
	out.WriteString(text[last:])
	return out.String()
}

// scrubPII replaces email addresses, card-like digit runs, IPv4 addresses and
// phone numbers with placeholders. Questions and SQL reach telemetry as free text, so they
// are scrubbed before any content is recorded on a span.
func scrubPII(text string) string {
	for _, p := range piiPatterns {
		if p.pattern == ipv4Pattern {
			text = replaceIPv4(text, p.replacement)
			continue
		}
		text = p.pattern.ReplaceAllString(text, p.replacement)
	}
	return text
}

// truncateRunes cuts text to at most max runes, so a multi-byte character is
// never split in half.
func truncateRunes(text string, max int) string {
	if len(text) <= max {
		return text
	}
	runes := []rune(text)
	if len(runes) <= max {
		return text
	}
	return string(runes[:max])
}

func scrubAndTruncate(text string, max int) string {
	return truncateRunes(strings.TrimSpace(scrubPII(text)), max)
}
