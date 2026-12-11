# Frozen offline knowledge registry fixture

These seven JSON inputs are a test-only snapshot of canonical registry data at
`68a44cf50db3c7d5415d5e5b112310dca4b10e4d` (2026-12-10 JST), used with synthetic observations, candidates and receipts.
They are not current evidence, a second canonical registry, or a publication source.

Unit tests must not inherit future knowledge adoption, maintenance states, or dates.
Use explicit per-test overrides for scenario-specific states and keep related
fixture records coherent. Do not periodically synchronize these inputs with master.
Change them only when a test scenario or schema actually requires it.

Production registry/schema/render/integration validation continues to use the
real registry; this snapshot is only used by offline fixture helpers.
