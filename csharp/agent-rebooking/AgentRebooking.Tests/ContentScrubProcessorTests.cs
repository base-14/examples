using System.Diagnostics;
using System.Text.Json.Nodes;
using AgentRebooking.Telemetry;
using AgentRebooking.Tests.Support;
using OpenTelemetry;
using OpenTelemetry.Trace;

namespace AgentRebooking.Tests;

public class ContentScrubProcessorTests
{
    [Theory]
    [InlineData("mail jane@example.com now", "mail [EMAIL] now")]
    [InlineData("host 192.168.7.9 failed", "host [IP] failed")]
    [InlineData("server 10.9.8.7.", "server [IP].")]
    [InlineData("call 415-555-0100 or (415) 555-0101.", "call [PHONE] or [PHONE].")]
    public void ScrubsEmailsIpv4AddressesAndPhoneNumbers(string text, string expected)
    {
        Assert.Equal(expected, ContentScrubProcessor.ScrubPii(text));
    }

    [Theory]
    [InlineData("booking BK-1002 on flight UA-4155550100")]
    [InlineData("release v1.2.3.4, build 1.2.3.4.5, octet 256.1.1.1")]
    [InlineData("epoch 1735084800 and 415-555-01000")]
    public void LeavesIdsVersionsAndBareDigitRunsAlone(string text)
    {
        Assert.Equal(text, ContentScrubProcessor.ScrubPii(text));
    }

    [Fact]
    public void ScrubsEveryStringInJsonContentAndKeepsItJson()
    {
        var content = """
            [{"role":"user","parts":[{"type":"text","content":"Reach me:\njane@example.com"}]},
             {"role":"assistant","parts":[{"type":"tool_call","id":"c1","name":"rebook",
               "arguments":{"booking":"BK-1002","seats":2,"host":"10.0.0.1"}}]}]
            """;

        var scrubbed = JsonNode.Parse(ContentScrubProcessor.ScrubContent(content))!;

        Assert.Equal("Reach me:\n[EMAIL]", (string?)scrubbed[0]!["parts"]![0]!["content"]);
        var arguments = scrubbed[1]!["parts"]![0]!["arguments"]!;
        Assert.Equal("BK-1002", (string?)arguments["booking"]);
        Assert.Equal(2, (int)arguments["seats"]!);
        Assert.Equal("[IP]", (string?)arguments["host"]);
    }

    [Fact]
    public void ScrubsTextThatIsNotJsonAsItIs()
    {
        Assert.Equal("reach [EMAIL]", ContentScrubProcessor.ScrubContent("reach jane@example.com"));
    }

    [Fact]
    public void KeepsNonAsciiAndPlusSignsUnescaped()
    {
        Assert.Equal("""["Zürich +2 nights"]""", ContentScrubProcessor.ScrubContent("""["Zürich +2 nights"]"""));
    }

    [Fact]
    public void TheRegisteredProviderExportsOnlyScrubbedContentTags()
    {
        var recorder = new RecordingProcessor();
        using var provider = TelemetryRegistration
            .ConfigureTracing(Sdk.CreateTracerProviderBuilder())
            .AddProcessor(recorder)
            .Build();

        using var source = new ActivitySource(Sources.AgentFramework);
        using (var activity = source.StartActivity("content-scrub-probe"))
        {
            Assert.NotNull(activity);
            activity.SetTag("gen_ai.tool.call.arguments", """{"email":"jane@example.com"}""");
            activity.SetTag("gen_ai.tool.call.result", """{"phone":"415-555-0100"}""");
            activity.SetTag("gen_ai.input.messages",
                """[{"role":"user","parts":[{"type":"text","content":"from 172.16.4.5"}]}]""");
            activity.SetTag("server.address", "10.0.0.1");
        }

        var ended = Assert.Single(recorder.Ended, a => a.OperationName == "content-scrub-probe");
        Assert.Equal("""{"email":"[EMAIL]"}""", ended.GetTagItem("gen_ai.tool.call.arguments"));
        Assert.Equal("""{"phone":"[PHONE]"}""", ended.GetTagItem("gen_ai.tool.call.result"));
        Assert.Equal(
            """[{"role":"user","parts":[{"type":"text","content":"from [IP]"}]}]""",
            ended.GetTagItem("gen_ai.input.messages"));
        Assert.Equal("10.0.0.1", ended.GetTagItem("server.address"));
    }
}
