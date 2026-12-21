# Realtime voice providers

Nyx can use one of three speech-to-speech providers for its live voice session:

| Provider | API | Default model |
| --- | --- | --- |
| Gemini Live | Google GenAI Live | \`gemini-4-live\` |
| OpenAI Realtime | Realtime WebSocket | \`gpt-realtime-2.1\` |
| Grok Voice | xAI Realtime WebSocket | \`grok-voice-latest\` |

## Configure

1. Open the Nyx bar and type \`/settings\`.
2. In **Voice AI**, choose Gemini Live, OpenAI Realtime, or Grok Voice.
3. Scroll to **API keys**, click the matching provider key row, paste the key and press Enter.
4. Start a voice session with the microphone button.

Keys are read from Windows Credential Manager. They are not written to \`results/settings.json\`. Environment variables are also supported: \`GEMINI_API_KEY\`, \`OPENAI_API_KEY\`, and \`XAI_API_KEY\`.

The installer offers all three key fields, but none is required. Leave any field blank and add the key later in Nyx settings. A provider without a saved key reports which key is missing and does not silently switch to another provider.

## Notes

- OpenAI Realtime and Grok Voice use a shared event-based WebSocket adapter. Nyx converts its 16 kHz microphone blocks to 24 kHz PCM and maps provider audio, transcripts, images, and function calls into the existing agent session interface.
- The active provider applies to both voice sessions and typed tasks sent through the Live agent.
- Provider usage is billed by the selected provider. Gemini remains the default for existing installations.
