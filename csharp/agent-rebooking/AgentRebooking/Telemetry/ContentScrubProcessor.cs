using System.Diagnostics;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using OpenTelemetry;

namespace AgentRebooking.Telemetry;

/// <summary>
/// Scrubs emails, IPv4 addresses and phone numbers from the content tags Agent Framework and
/// Microsoft.Extensions.AI write when sensitive-data capture is on. It runs in OnEnd, after the
/// last tag is set, and is registered ahead of the exporter, which reads the scrubbed tags.
/// </summary>
internal sealed partial class ContentScrubProcessor : BaseProcessor<Activity>
{
    public static readonly string[] ContentTags =
    [
        "gen_ai.input.messages",
        "gen_ai.output.messages",
        "gen_ai.system_instructions",
        "gen_ai.tool.call.arguments",
        "gen_ai.tool.call.result",
    ];

    // Telemetry text, not HTML: the default encoder would turn quotes, plus signs and every
    // non-ASCII character into \u escapes.
    private static readonly JsonSerializerOptions WriteOptions =
        new() { Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping };

    public override void OnEnd(Activity data)
    {
        foreach (var tag in ContentTags)
        {
            if (data.GetTagItem(tag) is string value)
            {
                data.SetTag(tag, ScrubContent(value));
            }
        }
    }

    /// <summary>
    /// The content is JSON text. Scrubbing each parsed string rather than the raw text keeps an
    /// escape such as <c>\n</c> from being read as part of an address and keeps the result valid
    /// JSON. Text that is not JSON is scrubbed as it is.
    /// </summary>
    public static string ScrubContent(string value)
    {
        JsonNode? node;
        try
        {
            node = JsonNode.Parse(value);
        }
        catch (JsonException)
        {
            return ScrubPii(value);
        }

        return node is null ? value : ScrubNode(node).ToJsonString(WriteOptions);
    }

    public static string ScrubPii(string text)
    {
        text = Email().Replace(text, "[EMAIL]");
        text = Ipv4().Replace(text, "[IP]");
        return Phone().Replace(text, "[PHONE]");
    }

    private static JsonNode ScrubNode(JsonNode node)
    {
        if (IsString(node))
        {
            return JsonValue.Create(ScrubPii(node.GetValue<string>()));
        }

        if (node is JsonObject obj)
        {
            foreach (var key in obj.Select(pair => pair.Key).ToList())
            {
                ScrubSlot(obj[key], scrubbed => obj[key] = scrubbed);
            }
        }
        else if (node is JsonArray array)
        {
            for (var i = 0; i < array.Count; i++)
            {
                var index = i;
                ScrubSlot(array[index], scrubbed => array[index] = scrubbed);
            }
        }

        return node;
    }

    // Containers are scrubbed in place. A string is replaced, since a JsonValue is immutable.
    private static void ScrubSlot(JsonNode? child, Action<JsonNode> replace)
    {
        if (child is null)
        {
            return;
        }

        if (IsString(child))
        {
            replace(ScrubNode(child));
        }
        else
        {
            ScrubNode(child);
        }
    }

    private static bool IsString(JsonNode node) =>
        node is JsonValue value && value.GetValueKind() == JsonValueKind.String;

    [GeneratedRegex(@"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")]
    private static partial Regex Email();

    // Each octet 0-255. A dotted quad inside a longer dotted number, such as a five-part
    // version string, is left alone.
    [GeneratedRegex(@"(?<!\d\.)\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b(?!\.\d)")]
    private static partial Regex Ipv4();

    // North American numbers with separators. Bare digit runs are left alone, so ids,
    // timestamps and booking references are not rewritten.
    [GeneratedRegex(@"(?<![\w.+-])(?:\+?1[-\s])?(?:\(\d{3}\)\s?|\d{3}[-.\s])\d{3}[-.\s]\d{4}(?![\w-]|\.\d)")]
    private static partial Regex Phone();
}
