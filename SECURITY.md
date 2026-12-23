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
