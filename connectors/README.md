# connectors/ — Slovak data-source adapters
One module per source (see ../DATA-SK.md for endpoints + access tags). Each
connector DECLARES which schema series/entities it provides, pulls, and maps to
the canonical schema with provenance. Priority (S0 wedge): rpo · registeruz · crz ·
finsprava · rpvs · uvo/ted. Study ../AGORA/data/connectors for the pattern, and
byrokrat-sk/register-parser + ShepDogSk/rpo-mcp-server before writing new scrapers.
