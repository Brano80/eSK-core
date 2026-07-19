# schema/ — the canonical data model (NEW, entity-level)
The linchpin. Defines entities (companies, persons/owners, government bodies,
banks, insurers), their identifiers (IČO for firms), relationships (owns, contracts-
with, files), and SNA-style accounts/instruments/flows. Everything else maps to
these names. Design fresh for entity-level data — do NOT lift AGORA's macro schema.
Every value carries a provenance tag: observed / mirrored / balance-estimated.
