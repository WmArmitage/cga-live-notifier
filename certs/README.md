# CGA intermediate certificate

`godaddy-g2-intermediate.pem` is GoDaddy's public **Go Daddy Secure Certificate
Authority - G2** intermediate, downloaded from the
[official HTTPS certificate repository](https://certs.godaddy.com/repository/gdig2.crt.pem).
It contains no private key or user credential.

DER SHA-256 fingerprint:
`973a41276ffd01e027a2aad49e34c37846d3e976ff6a620b6712e33832041aa6`

CGA currently supplies only its leaf certificate. The calendar client loads this
missing intermediate alongside the normal Requests/certifi root authorities.
Hostname validation, certificate expiry and a full chain to a trusted root remain
required; partial-chain trust is disabled. The fingerprint is checked before use.
If CGA changes issuers, update the supplied intermediate and its fingerprint after
verifying the new chain. Do not turn off TLS verification to work around changes.
