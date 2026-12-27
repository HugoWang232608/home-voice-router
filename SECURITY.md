# Security

Home Voice Router is designed for a trusted home LAN, not for direct exposure to
the public internet.

## Deployment boundaries

- Keep the service bound to `127.0.0.1` or a private LAN IPv4 address.
- Put a firewall or reverse proxy with TLS and rate limiting in front of it if
  remote access is required. Do not port-forward the Router directly.
- Keep `~/.config/home-voice-router/settings.json` at mode `600`.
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
- Paired clients can change preferences, create actual scheduled actions and
  update settings. If you configure a service controller, they may also restart
  the Router. Only pair trusted devices. Revoke sessions locally when needed.
- Keep `~/.local/share/home-voice-router/` private. It may contain structured
  preferences, pending schedules, log files, configuration backups and TLS keys.
  Never commit this directory, personal YAML changes, or speaker configuration.
- Voice confirmation is enabled by default except for explicitly allowed local
  actions. Review `immediate` and `confirm_writes` before deployment. A scheduled
  action runs without another prompt at its due time after device validation.
