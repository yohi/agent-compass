const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {webcrypto, createHash} = require("node:crypto");

const scriptPath = path.resolve(__dirname, "../web/changelog.js");
const hasScript = fs.existsSync(scriptPath);
test("the dedicated changelog client is present", () => {
  assert.ok(hasScript, "web/changelog.js must be built with the portal");
});
test("changelog theme control and shared stylesheet expose accessible light and dark modes", () => {
  const html = fs.readFileSync(path.resolve(__dirname, "../web/changelog.html"), "utf8");
  assert.match(html, /<button id="theme-toggle" type="button" aria-label="ダークモードに切り替え">ダーク<\/button>/);
  assert.doesNotMatch(html, /<button id="theme-toggle"[^>]*aria-pressed/);
  assert.match(html, /<button id="timezone-toggle"[^>]*role="switch"/);
  assert.match(html, /<button id="timezone-toggle"[^>]*aria-label="JSTで表示"[^>]*aria-checked="false"/);
  assert.match(html, /<link[^>]+href="\.\/style\.css"/);
});

if (hasScript) {
  const repo = "https://github.com/yohi/agent-compass";
  const commit = "a".repeat(40);
  const history = {
    schema_version: 1,
    history_complete: true,
    latest_knowledge_update: "2026-12-04T12:00:00Z",
    entries: [
      {
        id: "1".repeat(64),
        timeline: "knowledge",
        change_type: "added",
        record_type: "practice",
        record_id: "BP-001",
        commit,
        commit_utc: "2026-12-04T18:00:00Z",
        summary: {
          en: "<img src=x onerror=alert(1)> New practice",
          ja: "新しいプラクティス",
        },
        source_links: [{
          id: "fixture-source",
          publisher: "Fixture",
          url: "javascript:alert(1)",
        }],
        pull_request: null,
      },
      {
        id: "2".repeat(64),
        timeline: "software",
        version: "0.12.0",
        release_label: "Unreleased",
        release_date: null,
        summary: {en: "Offline changelog.", ja: "オフライン変更履歴。"},
      },
      {
        id: "3".repeat(64),
        timeline: "knowledge",
        change_type: "updated",
        record_type: "source",
        record_id: "SRC-1",
        commit: "b".repeat(40),
        commit_utc: "2026-12-03T12:00:00Z",
        summary: {en: "Source inspection metadata.", ja: "情報源の確認メタデータ。"},
        source_links: [{
          id: "fixture-source",
          publisher: "Fixture",
          url: "https://fixture.example/source",
        }],
        pull_request: {
          number: 42,
          url: repo + "/pull/42",
        },
      },
    ],
  };

  class Element {
    constructor(tag = "div") {
      this.tagName = tag.toUpperCase();
      this.children = [];
      this.attrs = {};
      this.handlers = {};
      this.text = "";
      this.type = "";
      this.disabled = false;
      this.tabIndex = tag === "button" ? 0 : -1;
    }
    get textContent() {
      return this.text + this.children.map(child => child.textContent).join("");
    }
    set textContent(value) {
      this.text = String(value);
      this.children = [];
    }
    set innerHTML(_value) {
      throw new Error("innerHTML is forbidden for changelog content");
    }
    append(...nodes) {
      this.children.push(...nodes);
    }
    replaceChildren(...nodes) {
      this.text = "";
      this.children = nodes;
    }
    setAttribute(name, value) {
      this.attrs[name] = String(value);
    }
    getAttribute(name) {
      return this.attrs[name] ?? null;
    }
    addEventListener(name, callback) {
      this.handlers[name] = callback;
    }
    fire(name) {
      this.handlers[name]?.({currentTarget: this, target: this});
    }
    click() {
      this.fire("click");
    }
  }

  const textNode = text => {
    const node = new Element("#text");
    node.textContent = text;
    return node;
  };
  const response = value => ({ok: true, json: async () => value});
  const binary = value => ({ok: true, arrayBuffer: async () => value});
  function countTag(node, tag) {
    return (node.tagName === tag ? 1 : 0)
      + node.children.reduce((count, child) => count + countTag(child, tag), 0);
  }
  function collect(node, tag, result = []) {
    if (node.tagName === tag) result.push(node);
    for (const child of node.children) collect(child, tag, result);
    return result;
  }
  async function until(predicate, description = "the expected state", timeoutMs = 5000) {
    const deadline = Date.now() + timeoutMs;
    while (true) {
      if (predicate()) return;
      if (Date.now() >= deadline) {
        assert.fail(`changelog page did not reach ${description} within ${timeoutMs}ms`);
      }
      // Poll the observed state; the timeout bounds stalled fetch/WebCrypto work in CI.
      await new Promise(resolve => setTimeout(resolve, 10));
    }
  }

  async function harness({
    tamper = false,
    historySource = null,
    defer = false,
    loadScript = null,
    storedTimezone = null,
    storedTheme = null,
    storageThrows = false,
    systemDark = false,
  } = {}) {
    const nodes = new Map();
    for (const id of [
      "language", "filter-all", "filter-knowledge", "filter-software",
      "changelog-status", "changelog-list", "timezone-toggle", "theme-toggle",
    ]) {
      nodes.set(id, new Element(
        id.startsWith("filter-") || id === "language"
          || id === "timezone-toggle" || id === "theme-toggle"
          ? "button"
          : "div",
      ));
    }
    const raw = Buffer.from(JSON.stringify(historySource ?? history));
    const manifest = {
      schema_version: 1,
      base_url: "https://yohi.github.io/agent-compass/",
      files: {
        "api/v1/changelog.json": {
          bytes: raw.length,
          sha256: tamper
            ? "0".repeat(64)
            : createHash("sha256").update(raw).digest("hex"),
        },
      },
    };
    let deferred = null;
    const storage = new Map();
    const mediaQuery = {matches: systemDark, handlers: {}};
    mediaQuery.addEventListener = (event, handler) => {
      mediaQuery.handlers[event] = handler;
    };
    const setSystemDark = value => {
      mediaQuery.matches = value;
      mediaQuery.handlers.change?.({matches: value});
    };
    if (storedTimezone !== null) storage.set("agent-compass-timezone", storedTimezone);
    if (storedTheme !== null) storage.set("agent-compass-theme", storedTheme);
    const previous = new Map();
    const appPath = scriptPath;
    const scriptLoader = loadScript ?? (() => require(appPath));
    const previousModule = require.cache[appPath];
    const fetch = url => {
      if (url === "./api/v1/manifest.json") return Promise.resolve(response(manifest));
      if (url === "./api/v1/changelog.json") {
        return defer
          ? new Promise(resolve => { deferred = resolve; })
          : Promise.resolve(binary(raw));
      }
      throw new Error("unexpected network request: " + url);
    };
    const globals = {
      document: {
        getElementById: id => nodes.get(id) || new Element(),
        createElement: tag => new Element(tag),
        createTextNode: textNode,
        documentElement: {lang: "en", dataset: {}},
        querySelector: () => null,
        querySelectorAll: () => [],
      },
      fetch,
      crypto: webcrypto,
      matchMedia: () => mediaQuery,
      localStorage: {
        getItem: key => {
          if (storageThrows) throw new Error("storage unavailable");
          return storage.get(key) ?? null;
        },
        setItem: (key, value) => {
          if (storageThrows) throw new Error("storage unavailable");
          storage.set(key, value);
        },
      },
    };
    async function cleanup() {
      try {
        defer = false;
        if (deferred !== null) {
          const resolve = deferred;
          deferred = null;
          resolve(binary(raw));
        }
        await until(
          () => !/[Vv]erifying|確認しています/.test(
            nodes.get("changelog-status").textContent,
          ),
          "a terminal verification status during cleanup",
        );
      } finally {
        delete require.cache[appPath];
        if (previousModule !== undefined) require.cache[appPath] = previousModule;
        for (const [key, descriptor] of previous) {
          if (descriptor === undefined) delete globalThis[key];
          else Object.defineProperty(globalThis, key, descriptor);
        }
      }
    }
    try {
      for (const [key, value] of Object.entries(globals)) {
        previous.set(key, Object.getOwnPropertyDescriptor(globalThis, key));
        Object.defineProperty(globalThis, key, {
          value, configurable: true, writable: true,
        });
      }
      delete require.cache[appPath];
      scriptLoader();
      return {
        nodes,
        storage,
        cleanup,
        setSystemDark,
        ready: () => deferred !== null,
        resolve: () => deferred?.(binary(raw)),
      };
    } catch (error) {
      try {
        await cleanup();
      } catch (cleanupError) {
        if (error instanceof Error) error.cleanupError = cleanupError;
        else console.error("changelog harness cleanup failed", cleanupError);
      }
      throw error;
    }
  }

  test("knowledge timestamps toggle from UTC to JST and persist across page loads", async () => {
    const h = await harness();
    try {
      const list = h.nodes.get("changelog-list");
      await until(() => list.children.length === 3);
      assert.match(list.children[0].textContent, /2026-12-04 18:00 UTC/);
      const timezone = h.nodes.get("timezone-toggle");
      assert.equal(timezone.getAttribute("role"), "switch");
      assert.equal(timezone.getAttribute("aria-checked"), "false");
      assert.equal(timezone.getAttribute("aria-label"), "Display in JST");
      timezone.click();
      assert.equal(h.storage.get("agent-compass-timezone"), "JST");
      assert.equal(timezone.getAttribute("aria-checked"), "true");
      assert.equal(timezone.getAttribute("aria-label"), "Display in JST");
      assert.match(list.children[0].textContent, /2026-12-05 03:00 JST/);
      assert.match(list.children[1].textContent, /2026-12-03 21:00 JST/);
      assert.match(list.children[2].textContent, /Unreleased/);
      h.nodes.get("language").click();
      assert.equal(timezone.getAttribute("aria-label"), "JSTで表示");
    } finally {
      await h.cleanup();
    }

    const saved = await harness({storedTimezone: "JST"});
    try {
      const list = saved.nodes.get("changelog-list");
      await until(() => list.children.length === 3);
      assert.equal(saved.nodes.get("timezone-toggle").getAttribute("aria-checked"), "true");
      assert.match(list.children[0].textContent, /2026-12-05 03:00 JST/);
      assert.ok(list.children[0].textContent.includes("New practice"));
      assert.ok(list.children[1].textContent.includes("Source inspection"));
    } finally {
      await saved.cleanup();
    }

    const invalid = await harness({storedTimezone: "PST"});
    try {
      const list = invalid.nodes.get("changelog-list");
      await until(() => list.children.length === 3);
      assert.equal(invalid.nodes.get("timezone-toggle").getAttribute("aria-checked"), "false");
      assert.match(list.children[0].textContent, /2026-12-04 18:00 UTC/);
    } finally {
      await invalid.cleanup();
    }
  });

  test("changelog restores saved theme and toggles with storage fallback", async () => {
    const dark = await harness({storedTheme: "dark"});
    try {
      const button = dark.nodes.get("theme-toggle");
      assert.equal(globalThis.document.documentElement.dataset.theme, "dark");
      assert.equal(button.type, "button");
      assert.equal(button.getAttribute("aria-pressed"), null);
      assert.equal(button.getAttribute("aria-label"), "Switch to light mode");
      assert.equal(button.textContent, "Light");
      button.click();
      assert.equal(globalThis.document.documentElement.dataset.theme, "light");
      assert.equal(dark.storage.get("agent-compass-theme"), "light");
      assert.equal(button.getAttribute("aria-pressed"), null);
      assert.equal(button.getAttribute("aria-label"), "Switch to dark mode");
      dark.nodes.get("language").click();
      assert.equal(button.getAttribute("aria-label"), "ダークモードに切り替え");
    } finally {
      await dark.cleanup();
    }

    const unavailable = await harness({storageThrows: true});
    try {
      assert.equal(globalThis.document.documentElement.dataset.theme, undefined);
      unavailable.nodes.get("theme-toggle").click();
      assert.equal(globalThis.document.documentElement.dataset.theme, "dark");
    } finally {
      await unavailable.cleanup();
    }

    const invalid = await harness({storedTheme: "sepia"});
    try {
      assert.equal(globalThis.document.documentElement.dataset.theme, undefined);
      assert.equal(invalid.nodes.get("theme-toggle").getAttribute("aria-pressed"), null);
      assert.equal(invalid.nodes.get("theme-toggle").getAttribute("aria-label"), "Switch to dark mode");
    } finally {
      await invalid.cleanup();
    }

    const systemDark = await harness({systemDark: true});
    try {
      assert.equal(globalThis.document.documentElement.dataset.theme, undefined);
      assert.equal(systemDark.nodes.get("theme-toggle").getAttribute("aria-pressed"), null);
      assert.equal(
        systemDark.nodes.get("theme-toggle").getAttribute("aria-label"),
        "Switch to light mode",
      );
    } finally {
      await systemDark.cleanup();
    }
  });

  test("changelog theme control tracks live system changes until the user chooses a theme", async () => {
    const h = await harness();
    try {
      const button = h.nodes.get("theme-toggle");
      assert.equal(button.getAttribute("aria-pressed"), null);
      h.setSystemDark(true);
      assert.equal(globalThis.document.documentElement.dataset.theme, undefined);
      assert.equal(button.getAttribute("aria-pressed"), null);
      assert.equal(button.getAttribute("aria-label"), "Switch to light mode");
      button.click();
      assert.equal(globalThis.document.documentElement.dataset.theme, "light");
      h.setSystemDark(false);
      assert.equal(button.getAttribute("aria-pressed"), null);
      assert.equal(button.getAttribute("aria-label"), "Switch to dark mode");
    } finally {
      await h.cleanup();
    }
  });

  test("changelog filters, language toggle and untrusted content fail safely", async () => {
    const h = await harness();
    try {
      const list = h.nodes.get("changelog-list");
      await until(() => list.children.length === 3);
      assert.match(list.children[0].textContent, /New practice/);
      assert.match(list.children[1].textContent, /Source inspection/);
      assert.equal(countTag(list, "IMG"), 0);
      assert.equal(
        collect(list, "A").some(link => link.getAttribute("href")?.startsWith("javascript:")),
        false,
      );
      assert.ok(collect(list, "A").some(
        link => link.getAttribute("href") === repo + "/pull/42",
      ));

      const knowledge = h.nodes.get("filter-knowledge");
      assert.equal(knowledge.tagName, "BUTTON");
      assert.equal(knowledge.type, "button");
      assert.equal(knowledge.tabIndex, 0);
      knowledge.click();
      assert.equal(list.children.length, 2);
      assert.equal(knowledge.getAttribute("aria-pressed"), "true");
      h.nodes.get("filter-software").click();
      assert.equal(list.children.length, 1);
      assert.match(list.textContent, /Offline changelog/);
      h.nodes.get("language").click();
      assert.match(list.textContent, /オフライン変更履歴/);
    } finally {
      await h.cleanup();
    }
  });

  test("manifest digest mismatch leaves the changelog empty", async () => {
    const h = await harness({tamper: true});
    try {
      await until(() => /Verified changelog unavailable/i.test(
        h.nodes.get("changelog-status").textContent,
      ));
      assert.equal(h.nodes.get("changelog-list").children.length, 0);
      assert.match(h.nodes.get("changelog-status").textContent, /unavailable|取得できません/i);
    } finally {
      await h.cleanup();
    }
  });

  test("software rows show the release version", async () => {
    const h = await harness();
    try {
      const list = h.nodes.get("changelog-list");
      await until(() => list.children.length === 3);
      h.nodes.get("filter-software").click();
      assert.equal(list.children.length, 1);
      // The release identity is rendered, not silently dropped.
      assert.match(list.textContent, /0\.12\.0/);
      assert.match(list.textContent, /Offline changelog/);
      assert.ok(!countTag(list, "SCRIPT"));
    } finally {
      await h.cleanup();
    }
  });

  test("verification status is re-derived from stored state on every redraw", async () => {
    const complete = await harness();
    try {
      await until(() => complete.nodes.get("changelog-list").children.length === 3);
      assert.equal(complete.nodes.get("changelog-status").textContent, "");
      complete.nodes.get("language").click();
      complete.nodes.get("filter-software").click();
      assert.equal(complete.nodes.get("changelog-status").textContent, "");
      complete.nodes.get("language").click();
      assert.equal(complete.nodes.get("changelog-status").textContent, "");
    } finally {
      await complete.cleanup();
    }

    // Incomplete history: the bounded-preview warning follows the language
    // toggle instead of keeping the stale first-load text.
    const incomplete = await harness({
      historySource: {...history, history_complete: false},
    });
    try {
      const status = incomplete.nodes.get("changelog-status");
      await until(() => /Git history is incomplete/i.test(status.textContent));
      incomplete.nodes.get("language").click();
      await until(() => status.textContent.includes("Git履歴が不完全です"));
      incomplete.nodes.get("language").click();
      await until(() => /Git history is incomplete/i.test(status.textContent));
      // Entries keep rendering across the redraws too.
      assert.equal(incomplete.nodes.get("changelog-list").children.length, 3);
    } finally {
      await incomplete.cleanup();
    }

    // While a load is in flight the page reports verification in progress.
    const pending = await harness({defer: true});
    try {
      await until(() => /[Vv]erifying|確認しています/.test(
        pending.nodes.get("changelog-status").textContent,
      ));
      await until(() => pending.ready());
      pending.resolve();
      await until(() => pending.nodes.get("changelog-list").children.length === 3);
      assert.equal(pending.nodes.get("changelog-status").textContent, "");
    } finally {
      await pending.cleanup();
    }

    // A failed verification stays labeled after redraws.
    const failed = await harness({tamper: true});
    try {
      const status = failed.nodes.get("changelog-status");
      await until(() => /Verified changelog unavailable/i.test(status.textContent));
      failed.nodes.get("language").click();
      await until(() => status.textContent.includes("変更履歴を検証できません"));
    } finally {
      await failed.cleanup();
    }
  });

  test("delayed changelog verification waits for the terminal history state", async () => {
    const incomplete = await harness({
      historySource: {...history, history_complete: false},
      defer: true,
    });
    try {
      const status = incomplete.nodes.get("changelog-status");
      await until(() => incomplete.ready());

      let turns = 0;
      const release = new Promise(resolve => {
        function advance() {
          turns += 1;
          if (turns === 150) {
            incomplete.resolve();
            resolve();
          } else {
            setImmediate(advance);
          }
        }
        setImmediate(advance);
      });
      const reached = await until(
        () => /Git history is incomplete/i.test(status.textContent),
      ).then(() => true, () => false);
      await release;
      await until(() => !/[Vv]erifying|確認しています/.test(status.textContent));
      assert.equal(
        reached,
        true,
        "verification should not time out after an arbitrary number of event-loop turns",
      );
    } finally {
      await incomplete.cleanup();
    }
  });

  test("cleanup settles deferred changelog work before restoring page globals", async () => {
    const pending = await harness({defer: true});
    let cleaned = false;
    try {
      await until(() => pending.ready());
      const status = pending.nodes.get("changelog-status");
      await pending.cleanup();
      cleaned = true;
      assert.doesNotMatch(status.textContent, /[Vv]erifying|確認しています/);
    } finally {
      if (!cleaned) await pending.cleanup();
    }
  });

  test("cleanup settles changelog fetch that starts after cleanup begins", async () => {
    const pending = await harness({
      defer: true,
      loadScript: () => {
        const status = globalThis.document.getElementById("changelog-status");
        status.textContent = "Verifying";
        setImmediate(async () => {
          await globalThis.fetch("./api/v1/changelog.json");
          status.textContent = "Verified";
        });
      },
    });
    await pending.cleanup();
    assert.equal(pending.nodes.get("changelog-status").textContent, "Verified");
  });

  test("harness restores globals before rejecting a script-load failure", async () => {
    const keys = ["document", "fetch", "crypto"];
    const before = new Map(keys.map(key => [
      key,
      Object.getOwnPropertyDescriptor(globalThis, key),
    ]));
    const setupFailure = new Error("injected script-load failure");
    let terminalObservedWithHarnessGlobals = false;
    const restored = () => keys.every(key => {
      const expected = before.get(key);
      const actual = Object.getOwnPropertyDescriptor(globalThis, key);
      if (expected === undefined || actual === undefined) return actual === expected;
      return Object.keys(expected).every(
        property => Object.is(actual[property], expected[property]),
      );
    });

    try {
      await assert.rejects(
        async () => harness({
          loadScript: () => {
            const statusNode = globalThis.document.getElementById("changelog-status");
            statusNode.textContent = "Verifying";
            const harnessDocument = globalThis.document;
            setImmediate(() => {
              terminalObservedWithHarnessGlobals = globalThis.document === harnessDocument;
              statusNode.textContent = "Verified";
            });
            throw setupFailure;
          },
        }),
        error => error === setupFailure,
      );
      assert.equal(terminalObservedWithHarnessGlobals, true);
      assert.equal(restored(), true, "globals must be restored before setup rejects");
    } finally {
      if (!restored()) await until(restored, "harness globals to be restored");
    }
  });

  test("setup failure remains primary when cleanup cannot reach terminal status", async () => {
    const before = Object.getOwnPropertyDescriptor(globalThis, "document");
    const setupFailure = new Error("original setup failure");
    await assert.rejects(
      harness({
        loadScript: () => {
          globalThis.document.getElementById("changelog-status").textContent = "Verifying";
          throw setupFailure;
        },
      }),
      error => error === setupFailure && error.cleanupError instanceof Error,
    );
    assert.deepEqual(Object.getOwnPropertyDescriptor(globalThis, "document"), before);
  });
}
