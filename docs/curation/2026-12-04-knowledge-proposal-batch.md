# Owner-approved manual knowledge curation — 2026-12-04

Status: prepared, pending merge. The Owner approved 14 unchanged candidates and eight limited revisions. This is the ordinary manual curation path in `docs/CURATION.md`, not a receipt from `adoption.py`. Original candidate PRs, JSON and identities remain unchanged.

Base: `8ea566eb8dee33463ed6480cad5d6c87aa4c41eb`. All 22 records are conditional and local_eval is not_verified. No new standing instructions, permissions, models, sources, automation, or model-selection evidence are introduced.

Current registered official documents were inspected for semantic support. Original normalized source snapshot hashes and evidence locators were NOT revalidated; they are recorded for provenance only. The MCP header scope is additionally supported by https://java.sdk.modelcontextprotocol.io/latest/server-modern/. No claim of original snapshot equivalence or local model effectiveness is made.

Registry count: 54 → 76. The renderer was reproduced and matched the baseline document exactly before rendering the additions. Full Python/Node tests and GitHub Actions are not yet verified at preparation.

| PR | Index | Practice | Decision | Placement |
|---|---:|---|---|---|
| [#7](https://github.com/yohi/agent-compass/pull/7) | 1 | BP-055 | AS_PROPOSED | author-guidance |
| [#7](https://github.com/yohi/agent-compass/pull/7) | 2 | BP-056 | AS_PROPOSED | author-guidance |
| [#7](https://github.com/yohi/agent-compass/pull/7) | 3 | BP-057 | AS_PROPOSED | author-guidance |
| [#8](https://github.com/yohi/agent-compass/pull/8) | 1 | BP-058 | REVISED | author-guidance |
| [#8](https://github.com/yohi/agent-compass/pull/8) | 2 | BP-059 | AS_PROPOSED | author-guidance |
| [#8](https://github.com/yohi/agent-compass/pull/8) | 3 | BP-060 | AS_PROPOSED | author-guidance |
| [#9](https://github.com/yohi/agent-compass/pull/9) | 1 | BP-061 | AS_PROPOSED | configuration / integration |
| [#9](https://github.com/yohi/agent-compass/pull/9) | 2 | BP-062 | AS_PROPOSED | author-guidance |
| [#12](https://github.com/yohi/agent-compass/pull/12) | 1 | BP-063 | AS_PROPOSED | author-guidance |
| [#12](https://github.com/yohi/agent-compass/pull/12) | 2 | BP-064 | AS_PROPOSED | author-guidance |
| [#13](https://github.com/yohi/agent-compass/pull/13) | 1 | BP-065 | REVISED | author-guidance |
| [#13](https://github.com/yohi/agent-compass/pull/13) | 2 | BP-066 | REVISED | author-guidance |
| [#13](https://github.com/yohi/agent-compass/pull/13) | 3 | BP-067 | AS_PROPOSED | author-guidance |
| [#14](https://github.com/yohi/agent-compass/pull/14) | 1 | BP-068 | AS_PROPOSED | configuration / integration |
| [#14](https://github.com/yohi/agent-compass/pull/14) | 2 | BP-069 | REVISED | configuration / integration |
| [#14](https://github.com/yohi/agent-compass/pull/14) | 3 | BP-070 | REVISED | configuration / integration |
| [#15](https://github.com/yohi/agent-compass/pull/15) | 1 | BP-071 | AS_PROPOSED | configuration / integration |
| [#15](https://github.com/yohi/agent-compass/pull/15) | 2 | BP-072 | REVISED | configuration / integration |
| [#15](https://github.com/yohi/agent-compass/pull/15) | 3 | BP-073 | AS_PROPOSED | configuration / integration |
| [#16](https://github.com/yohi/agent-compass/pull/16) | 1 | BP-074 | REVISED | configuration / api-or-runtime |
| [#16](https://github.com/yohi/agent-compass/pull/16) | 2 | BP-075 | REVISED | author-guidance |
| [#16](https://github.com/yohi/agent-compass/pull/16) | 3 | BP-076 | AS_PROPOSED | configuration / integration |

## Immutable candidate references

### PR #7

- HEAD: `d61f8e3a276886155f6088caf753cf6ec4999233`
- Proposal identity: `aac4fb473a796f5a8f23fc73fd2baf75ec7133e98ed81dd7732947b04d241ed5`
- Source: [cursor-agent-guide](https://cursor.com/blog/agent-best-practices)
- Partial source: true
- Original source SHA-256: `0f2fdc309c1c73959fe30330ace5a0be4052aa6bad1a0a2d0c94ad0ea7a11446`
- Original snapshot identity: `1451351e2ffa5ff3145563d4c4004c346a523358000e45b4a2db894eca780406`

### PR #8

- HEAD: `9a48070789df7e231e9b4dee20e8f8229dfe3b1d`
- Proposal identity: `9699323c2ec420a725e6ce58bd6ab7a6a189cac61a570f66945ee2ec2947aec5`
- Source: [gemini-prompting](https://aistudio.google.com/docs/prompting-strategies)
- Partial source: true
- Original source SHA-256: `0858b2ea08f4f6d788ea6ad6fcec914cebf53a7ef8ca26443f5cf3221fdef643`
- Original snapshot identity: `2b6fe535c685fd25e52b31956335252565085130e88a465614fb071d865a1254`

### PR #9

- HEAD: `e7b8a65209f53ccd0b0fc580cf8a9c2e6cb96fdc`
- Proposal identity: `a31a772e7d6ab6873c110f042b9266ad4527ab35ca04c883e822cfa00cc3d4cb`
- Source: [haiku55-guide](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-haiku-5-5)
- Partial source: true
- Original source SHA-256: `a52895e3e7c9c3f80e40b624c6249fd2d3c6e3d44c514857a17f0e6c9c7e0139`
- Original snapshot identity: `f8147e70a301cf5bb35921c8aba50606f22ca68fd4fd601f7ea591749b4a2c4a`

### PR #12

- HEAD: `b564602e7b99db6acc379855e3fba68e77c2b799`
- Proposal identity: `39677635da62fe9c64b09cf0ea4edfd4a07008fa6c8b23e79859b0fd929aa0ac`
- Source: [codex-harness](https://openai.com/index/harness-engineering/)
- Partial source: true
- Original source SHA-256: `190b62bcd924e6c61d2609c7ac237bdff0a521b1f09e42869aa626e5603f7e1f`
- Original snapshot identity: `1af7c6b078f1e824c653356b0c09106859b8a246ba7ba1a583ac7f8c77fe59ba`

### PR #13

- HEAD: `3ec59515324bea0e63579c82fbeb61fea24324b3`
- Proposal identity: `826de6e6ddaec8d7060d296a0fbd723f567c394f3e9492ffa4cb1a3126c6243f`
- Source: [codex-prompting](https://developers.openai.com/cookbook/examples/gpt-5/codex_prompting_guide)
- Partial source: true
- Original source SHA-256: `3bb028338f4c6035ee7e1c35a964f15f0e90a98b1e4ea350619134032316b2a4`
- Original snapshot identity: `df9f55a49cdc02c72357a66b30c35d69ccb1087dab3340c199ca8325e1fb3a59`

### PR #14

- HEAD: `045221eee08403ff74666cfb5925b38343fe526e`
- Proposal identity: `70ddfb78ea07713202e998758812c7094ed9907488771a1b0366335b39bf73fd`
- Source: [mcp](https://blog.modelcontextprotocol.io/posts/2026-07-28/)
- Partial source: false
- Original source SHA-256: `aea07dba71447cbe041745493402b62ba68e7fb6a7057733eff970f0f50b8112`
- Original snapshot identity: `66166ccd99d11f24e67f6aad0d90110ab8fa9ce9dfcabf42c3537cec434dcf24`

### PR #15

- HEAD: `02db5d3274f68871c664d4f2cbe5134ebf3fc37d`
- Proposal identity: `ad2c76bb94d0e040973e93a885a0e3431108d150a32a5bc0e26ab439d1ede564`
- Source: [sonnet55-guide](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-sonnet-5-5)
- Partial source: true
- Original source SHA-256: `1e67b6c18f73af84e1e0715ac469a63758b674dbe89707b740cf6443954f74d7`
- Original snapshot identity: `07e140cb7ef68e0dc54e5795c8fb9e1cc61817cd76c9d4fd550816683578ef51`

### PR #16

- HEAD: `504d68356427b34bd7576025f5d91f93a10cd3ae`
- Proposal identity: `e7f97a93c54905aa7c997e4e75d952564b4468558ceebee1a30f4f498b933636`
- Source: [claude-prompting](https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/claude-prompting-best-practices)
- Partial source: true
- Original source SHA-256: `c15a4b48fc888cb18646e0f37a0a03f62e818a4c1e1adead01de4c8d7643abe5`
- Original snapshot identity: `b98b935e810ad8999ba5839a285b24fc69fb84ff1aaf79211e85a4c9acb8c71b`

After this batch is merged, the original drafts should be dispositioned as superseded by the curated records rather than adopted a second time. No draft is closed by this change.
