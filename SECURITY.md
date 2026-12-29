# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| 0.5.x | ✅ |
| < 0.5 | ❌ |

## Reporting a Vulnerability

Please report security vulnerabilities **privately** by emailing **2381845510@qq.com** with the subject prefix `[JJJieWQD-Cltrl Security]`. Do not open a public Issue for security problems.

Include as much of the following as possible:

- A description of the issue and its potential impact;
- Steps to reproduce (proof-of-concept if available);
- Affected version (`/api/health` or UI version) and Windows/Python version;
- Any suggested mitigation.

You can expect an acknowledgement within a few days. Please allow reasonable time for a fix before public disclosure.

## Scope and Security Model

- `server.py` binds **127.0.0.1** only and serves a local single-user console. Do not expose it to a public network or bind it to `0.0.0.0` without adding authentication and transport security.
- The application is **read-only** with respect to simulation projects: it reads INP/STA/ODB metadata, CSVs and extracted JSON, and streams raw files for download. It must never execute or modify Abaqus jobs.
- Preview files are generated in memory. Real ODB contour exports use one serial `abaqus cae noGUI` child process writing only into a per-request temporary directory that is deleted in `finally`; only explicit downloads persist files, and multi-file ZIP archives are temporary and deleted after streaming.
- The desktop build embeds `index.html` and a local Python backend in a WebView2 window; no cloud service is used.
- Do not send real project paths, ODB files, personal data or unpublished research results in public Issues.

Thank you for helping keep JJJieWQD-Cltrl and its users safe.
