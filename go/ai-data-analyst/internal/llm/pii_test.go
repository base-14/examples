package llm

import (
	"testing"

	"github.com/stretchr/testify/assert"
)

func TestScrubPII(t *testing.T) {
	tests := []struct {
		name     string
		in       string
		expected string
	}{
		{"email", "write to ops@example.com today", "write to [EMAIL] today"},
		{"phone", "call 415-555-0100 now", "call [PHONE] now"},
		{"card", "card 4111 1111 1111 1111 expires", "card [CARD] expires"},
		{"ipv4", "host 192.168.7.9 failed", "host [IP] failed"},
		{"ipv4 at sentence end", "server 10.9.8.7.", "server [IP]."},
		{"ipv4 with email", "I am ops@example.com on 172.16.4.5", "I am [EMAIL] on [IP]"},
		{"out of range octet", "value 256.1.1.1 stays", "value 256.1.1.1 stays"},
		{"version string", "release v1.2.3.4 and 1.2.3.4.5", "release v1.2.3.4 and 1.2.3.4.5"},
		{"decimal", "GDP grew 2.5 percent", "GDP grew 2.5 percent"},
		{"clean text", "SELECT name FROM countries", "SELECT name FROM countries"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			assert.Equal(t, tt.expected, scrubPII(tt.in))
		})
	}
}

func TestTruncateRunesKeepsCharactersWhole(t *testing.T) {
	assert.Equal(t, "héllo", truncateRunes("héllo wörld", 5))
	assert.Equal(t, "短い", truncateRunes("短い文", 2))
	assert.Equal(t, "abc", truncateRunes("abc", 10))
}

func TestScrubAndTruncate(t *testing.T) {
	assert.Equal(t, "[EMAIL]", scrubAndTruncate("  ops@example.com  ", 100))
	assert.Equal(t, "ab", scrubAndTruncate("abcdef", 2))
}
