# Security

Home Voice Router is designed for a trusted home LAN, not for direct exposure to
the public internet.

## Deployment boundaries

- Keep the service bound to `127.0.0.1` or a private LAN IPv4 address.
- Put a firewall or reverse proxy with TLS and rate limiting in front of it if
  remote access is required. Do not port-forward the Router directly.
- Keep `~/.config/home-voice-router/settings.json` at mode `600`.
- The optional Songloft integration reads playlist metadata from the configured
  local database. Treat its personal token as an administrator credential.
  Keep `~/.config/home-voice-router/songloft.json` at mode `600`. Revoke the
  dedicated token in Songloft when retiring the integration.
- Never proxy or forward `/v1/music/*`. These internal Router endpoints check
  the direct client address and Router token. Only the local console backend
  should call them.
- Never commit HA storage, entity registries, `.env` files, API keys, tokens,
  personal paths, or logs.
- Review `config/permissions.yaml` before connecting a real Home Assistant
  instance. Area intersection, `deny_entities`, `read_only_devices`, and
  `outside_words` are enforced again locally before any action.

## Reporting

Please report security issues privately through GitHub Security Advisories on
the repository instead of opening a public issue with exploit details.

## Console, pairing and scheduled actions

- The local console on port 8771 checks the browser connection's OS user with
  `lsof`. Never forward or proxy this port. Use a trusted local account.
- Phone access is disabled by default. Configure a private IPv4 address with its
  prefix and enable it from the local console. Verify the self-signed certificate
  fingerprint on that console before entering a one-time pairing code.
- Paired clients can change preferences, schedule actions, read and delete
  conversation history, and authorize audio uploads. A configured service
  controller can also let them restart Router and ASR.
  Each browser is authorized for up to 90 days from pairing, including
  across restarts. Pair only trusted devices. Revoke a lost device from the local
  console. Disabling phone access revokes all sessions.
- With Songloft enabled, paired clients can browse local playlists and control
  the bound speaker within its device permissions. A track's play button
  immediately replaces the queue. Other playback controls ask for confirmation.
  Voice confirmation settings apply separately.
- Keep `~/.local/share/home-voice-router/` private. It may contain structured
  preferences, pending schedules, log files, configuration backups and TLS keys.
  The mobile/sessions.sqlite3 file contains credential digests and device metadata.
  Exclude this file from backups to avoid restoring revoked access. Never commit
  this directory, personal YAML changes, or speaker configuration.
- Voice confirmation is enabled by default except for explicitly allowed local
  actions. Review `immediate` and `confirm_writes` before deployment. A scheduled
  action runs without another prompt at its due time after device validation.

## Recordings and conversation history

- The [optional ASR service](asr/README.md) uses local recognition by default.
  A cloud primary receives every recording. An online fallback receives audio
  on local failure, including when the local model cannot load. Enabling slow
  fallback also sends a copy to DeepSeek after 1.5 seconds. The console asks
  for consent for each online comparison. Obtain consent from everyone who
  uses the speaker before enabling uploads.
- Even with local recognition, the optional chat model can receive transcripts,
  context and device readings. Use a separate ASR token with mode `600`.
  Keep `asr/config.yaml`, `asr.token`, recordings and databases out of Git.
- [Conversation history](docs/admin.md#对话记录) starts disabled. When enabled,
  paired clients can see up to 200 entries from the last seven days. Redaction
  covers only common patterns. Clear old entries separately after pausing.
  Playback reports describe the client process and cannot confirm audible sound.
