# Converter architecture
- Fetch catalog and per-item details through the exact HTTPS app API; the list alone cannot describe every episode or movie part.
- Preserve all detail entries in the owner/server catalog, including unavailable entries; never substitute the first catalog source when episode collections exist.
- Use direct MP4 downloads only for exact allowlisted public HTTPS hosts and explicit access checks; never bypass locked content or forward credentials.
- Keep original source URLs in owner/server data only; serving data exposes opaque media IDs and converted-media metadata.
- Keep offline regression tests for catalog completeness, parts, access restrictions and conversion resume; run them before updating GitHub.
