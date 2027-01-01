// Workflow-editing UI:
// 1. Approval card in the Assistant dock showing the core-computed plain-language diff, custom-node
//    warning badges, model licence status and a collapsible raw JSON diff.
// 2. Revision indicator and Revert workflow control in Fill, plus SettingsForm automatic refresh on
//    `plugins.changed` (without reloading).
// 3. Received-pack confirmation UI: when a run is refused as untrusted (`ProjectPluginUntrustedError`)
//    and from the Plugins drawer's Project override badge — showing the core-computed summary,
//    safety tiers, base-override warning and exact hashes, and posting those hashes on Confirm.
//    Every control that starts a run leads to it: Generate, Preprocess, Retry, Make final and the mask editor.
import { call } from "@komadirector/core-client";
import { developmentCore } from "@komadirector/shell-electron/core";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdir, writeFile } from "node:fs/promises";
import { createServer, type Server } from "node:http";
import path from "node:path";
import { after, afterEach, before, describe, test } from "node:test";
import type { Browser, Locator, Page } from "playwright-core";
import { PNG } from "pngjs";
import { BROWSERS, type Env, browserNames, openUi, projectWithCuts, saveOnFailure, startEnv } from "./harness.ts";

const coreDir = path.resolve(import.meta.dirname, "../../../../core");
const agentCommand = JSON.stringify([developmentCore(coreDir).python, path.join(coreDir, "tests", "fake_acp_agent.py")]);

const LONG_TEXT = `${"a quiet street ".repeat(40)}${"x".repeat(300)} the end`;

const entries = (page: Page, kind: string): Locator => page.locator(`[data-testid=assistant-entry][data-kind=${kind}]`);

function tinyPngBuffer(): Buffer {
  const png = new PNG({ width: 16, height: 16 });
  for (let i = 0; i < 16 * 16; i++) png.data.set([80, 140, 220, 255], i * 4);
  return PNG.sync.write(png);
}

function fakeObjectInfo(): Record<string, unknown> {
  return {
    CheckpointLoaderSimple: {
      python_module: "nodes",
      display_name: "Load Checkpoint",
      category: "loaders",
      input: { required: { ckpt_name: [["sd_xl_base_1.0.safetensors", "animagine.safetensors"]] } },
      output: ["MODEL", "CLIP", "VAE"],
      output_name: ["MODEL", "CLIP", "VAE"],
    },
    LoraLoader: {
      python_module: "nodes",
      display_name: "Load LoRA",
      category: "loaders",
      input: {
        required: {
          model: ["MODEL"],
          clip: ["CLIP"],
          lora_name: [["none", "ink.safetensors"]],
          strength_model: ["FLOAT", { default: 0.0, min: -2.0, max: 2.0 }],
          strength_clip: ["FLOAT", { default: 0.0, min: -2.0, max: 2.0 }],
        },
      },
      output: ["MODEL", "CLIP"],
      output_name: ["MODEL", "CLIP"],
    },
    CLIPTextEncode: {
      python_module: "nodes",
      display_name: "CLIP Text Encode",
      category: "conditioning",
      input: { required: { text: ["STRING", { multiline: true }], clip: ["CLIP"] } },
      output: ["CONDITIONING"],
      output_name: ["CONDITIONING"],
    },
    EmptyLatentImage: {
      python_module: "nodes",
      display_name: "Empty Latent Image",
      category: "latent",
      input: {
        required: {
          width: ["INT", { default: 1024, min: 64, max: 4096 }],
          height: ["INT", { default: 1024, min: 64, max: 4096 }],
          batch_size: ["INT", { default: 1, min: 1, max: 64 }],
        },
      },
      output: ["LATENT"],
      output_name: ["LATENT"],
    },
    KSampler: {
      python_module: "nodes",
      display_name: "KSampler",
      category: "sampling",
      input: {
        required: {
          model: ["MODEL"],
          seed: ["INT", { default: 0, min: 0, max: 9007199254740991 }],
          steps: ["INT", { default: 20, min: 1, max: 200 }],
          cfg: ["FLOAT", { default: 7.0, min: 0.0, max: 100.0 }],
          sampler_name: [["euler", "dpmpp_2m"]],
          scheduler: [["normal", "karras"]],
          positive: ["CONDITIONING"],
          negative: ["CONDITIONING"],
          latent_image: ["LATENT"],
          denoise: ["FLOAT", { default: 1.0, min: 0.0, max: 1.0 }],
        },
      },
      output: ["LATENT"],
      output_name: ["LATENT"],
    },
    VAEDecode: {
      python_module: "nodes",
      display_name: "VAE Decode",
      category: "latent",
      input: { required: { samples: ["LATENT"], vae: ["VAE"] } },
      output: ["IMAGE"],
      output_name: ["IMAGE"],
    },
    SaveImage: {
      python_module: "nodes",
      display_name: "Save Image",
      category: "image",
      output_node: true,
      input: { required: { images: ["IMAGE"], filename_prefix: ["STRING", { default: "ComfyUI" }] } },
      output: [],
      output_name: [],
    },
    LineArtPreprocessor: {
      python_module: "custom_nodes.comfyui_controlnet_aux",
      display_name: "LineArt Preprocessor",
      category: "image/preprocessors",
      input: {
        required: {
          image: ["IMAGE"],
          strength: ["FLOAT", { default: 0.5, min: 0.0, max: 1.0 }],
        },
      },
      output: ["IMAGE"],
      output_name: ["IMAGE"],
    },
  };
}

async function startFakeComfyServer(): Promise<{ url: string; close(): Promise<void> }> {
  const png = tinyPngBuffer();
  const objectInfo = JSON.stringify(fakeObjectInfo());
  const server: Server = createServer((req, res) => {
    const url = new URL(req.url ?? "/", "http://127.0.0.1");
    if (req.method === "GET" && url.pathname === "/system_stats") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ system: { comfyui_version: "0.3.10" } }));
      return;
    }
    if (req.method === "GET" && url.pathname === "/object_info") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(objectInfo);
      return;
    }
    if (req.method === "POST" && url.pathname === "/prompt") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ prompt_id: "p-e2e-1" }));
      return;
    }
    if (req.method === "GET" && url.pathname === "/history/p-e2e-1") {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(
        JSON.stringify({
          "p-e2e-1": {
            status: { completed: true, status_str: "success" },
            outputs: {
              "8": {
                images: [{ filename: "out.png", subfolder: "", type: "output" }],
              },
            },
          },
        }),
      );
      return;
    }
    if (req.method === "GET" && url.pathname === "/view") {
      res.writeHead(200, { "content-type": "image/png" });
      res.end(png);
      return;
    }
    res.writeHead(404);
    res.end();
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  if (!addr || typeof addr === "string") throw new Error("fake ComfyUI server has no port");
  return {
    url: `http://127.0.0.1:${addr.port}`,
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}

async function send(page: Page, text: string): Promise<void> {
  await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 30_000 });
  await page.getByTestId("assistant-input").and(page.locator(":placeholder-shown")).waitFor({ timeout: 10_000 });
  await page.getByTestId("assistant-input").fill(text);
  await page.locator("[data-testid=assistant-send]:enabled").waitFor({ timeout: 10_000 });
  await page.getByTestId("assistant-input").press("Enter");
}

async function idle(page: Page): Promise<void> {
  await page.getByTestId("assistant-state").and(page.locator("[data-state=ready]")).waitFor({ timeout: 60_000 });
}

async function turn(page: Page, text: string): Promise<string> {
  const replies = await entries(page, "agent").count();
  await send(page, text);
  await entries(page, "agent").nth(replies).waitFor({ timeout: 60_000 });
  await idle(page);
  return (await entries(page, "agent").last().textContent()) ?? "";
}

/** Writes a pack into the project folder as if it had come with the project; its hashes, as the core computes them. */
async function receivePack(folder: string, id: string, workflow: unknown, mapping: unknown): Promise<{ wfHash: string; mpHash: string }> {
  const wfBytes = Buffer.from(`${JSON.stringify(workflow, null, 2)}\n`, "utf8");
  const mpBytes = Buffer.from(`${JSON.stringify(mapping, null, 2)}\n`, "utf8");
  const wfHash = `sha256:${createHash("sha256").update(wfBytes).digest("hex")}`;
  const mpHash = `sha256:${createHash("sha256").update(mpBytes).digest("hex")}`;
  const packDir = path.join(folder, "workflows", id); // the folder is named like the id
  const at = "2026-12-14T00:00:00Z";
  await mkdir(packDir, { recursive: true });
  await writeFile(path.join(packDir, "workflow.json"), wfBytes);
  await writeFile(path.join(packDir, "mapping.json"), mpBytes);
  await writeFile(
    path.join(packDir, "meta.json"),
    JSON.stringify({
      schema_version: 1,
      pack_id: id,
      slug: id,
      origin: "bundled",
      origin_pack_id: id,
      active: true,
      current_revision: "r0001",
      created_at: at,
      updated_at: at,
      revisions: [{ id: "r0001", parent: null, created_at: at, workflow_hash: wfHash, mapping_hash: mpHash, note: "Received pack" }],
    }),
  );
  return { wfHash, mpHash };
}

/** The assistant edits a pack in Auto: no card is shown, and its answers say what is left to do. */
async function editInAuto(page: Page, env: Env, pluginId: string, steps: number): Promise<void> {
  const { workflow } = await call(env.client.api.GET("/plugins/{plugin_id}/workflow", { params: { path: { plugin_id: pluginId } } }));
  const sampler = Object.entries(workflow as Record<string, { class_type: string }>).find(([, node]) => node.class_type === "KSampler")![0];
  if (!(await page.getByTestId("assistant-input").isVisible())) await page.getByTestId("assistant-indicator").click();
  if ((await call(env.client.api.GET("/assistant"))).mode !== "auto") {
    await page.getByTestId("assistant-input").fill("hello"); // starts the agent
    await page.getByTestId("assistant-input").press("Enter");
    await entries(page, "agent").first().waitFor({ timeout: 30_000 });
    await idle(page);
    await page.getByTestId("assistant-mode").selectOption("auto");
    for (let i = 0; i < 50 && (await call(env.client.api.GET("/assistant"))).mode !== "auto"; i++) await page.waitForTimeout(100);
  }
  const ops = [{ op: "set_input", node_id: sampler, input: "steps", value: steps }];
  const staged = JSON.parse((await turn(page, `tool validate_workflow_edit ${JSON.stringify({ plugin_id: pluginId, ops })}`)).replace(/^result:\s*/, ""));
  assert.equal(staged.ok, true, JSON.stringify(staged));
  const args = { plugin_id: pluginId, proposal_id: staged.proposalId, workflow_hash: staged.workflowHash, mapping_hash: staged.mappingHash };
  const reply = await turn(page, `tool apply_workflow_edit ${JSON.stringify(args)}`);
  assert.match(reply, /edited without being shown on a card; confirm it before it runs/);
  assert.match(reply, /the user has to confirm it in the app first/);
  assert.equal(await page.getByTestId("approval-allow").count(), 0); // and nobody had to answer one
  await page.getByTestId("assistant-indicator").click();
}

const ALEFS = "\u05d0\u05d0\u05d0";
const BETS = "\u05d1\u05d1\u05d1";
/** A setting with two right-to-left values, side by side in its line. */
const RIGHT_TO_LEFT = {
  op: "set_parameter",
  name: "mood",
  spec: { type: "enum", title: "Mood", description: "Mood", default: ALEFS, choices: [ALEFS, BETS], targets: [{ node: "8", input: "filename_prefix" }] },
};

/** Whether the first of the two values is also shown first. */
const inOrder = (line: Locator): Promise<boolean> =>
  line.evaluate((el, values) => {
    const text = el.firstChild as Text;
    const [first, second] = values.map((value) => {
      const range = document.createRange();
      range.setStart(text, text.data.indexOf(value));
      range.setEnd(text, text.data.indexOf(value) + value.length);
      return range.getBoundingClientRect();
    });
    return first!.top === second!.top ? first!.right <= second!.left : first!.top < second!.top;
  }, [ALEFS, BETS]);

for (const name of browserNames) {
  describe(`workflow editing UI (${name})`, () => {
    let comfy: { url: string; close(): Promise<void> };
    let env: Env;
    let browser: Browser;
    let page: Page;
    afterEach(saveOnFailure(() => page, `workflow editing UI (${name})`));

    before(async () => {
      comfy = await startFakeComfyServer();
      env = await startEnv({ coreEnv: { KOMADIRECTOR_COMFYUI_URL: comfy.url } });
      await projectWithCuts(env, 2);
      browser = await BROWSERS[name]!.launch();
      page = await openUi(browser, env);
      await page.getByTestId("fill-workspace").waitFor();
    });

    after(async () => {
      await call(env.client.api.POST("/assistant/stop")).catch(() => undefined);
      await browser?.close();
      await env?.close();
      await comfy?.close();
    });

    test("shows workflow approval card, refreshes Fill settings on plugins.changed, and reverts workflow", async () => {
      // Pick generate.comfyui-t2i in Fill and verify initial bundled revision + settings form.
      await page.getByTestId("generate-plugin-select").selectOption("generate.comfyui-t2i");
      await page.getByTestId("workflow-revision-badge").filter({ hasText: "Bundled workflow" }).waitFor();
      assert.equal(await page.getByTestId("workflow-revert-btn").count(), 0);

      // Open Advanced to inspect the RJSF SettingsForm for generate.comfyui-t2i.
      await page.getByTestId("fill-advanced-toggle").click();
      await page.locator("#plugin-settings-generate_comfyui-t2i_steps").waitFor();
      assert.equal(await page.locator("#plugin-settings-generate_comfyui-t2i_lineart_strength").count(), 0);

      // Start the scripted ACP agent in the Assistant dock.
      await call(env.client.api.PUT("/connections", { body: { acpAgentCommand: agentCommand } }));
      await page.getByTestId("assistant-indicator").click();
      await page.getByTestId("assistant-agent-select").selectOption("prompt.acp-custom");
      await page.getByTestId("assistant-input").fill("hello");
      await page.getByTestId("assistant-input").press("Enter");
      await entries(page, "agent").first().waitFor({ timeout: 30_000 });
      await idle(page);

      // Stage a workflow edit that adds a custom node, adds a new parameter, and changes the checkpoint
      // (clearing model_license so the validator marks the new model's licence as unknown).
      const initialPack = await call(
        env.client.api.GET("/plugins/{plugin_id}/workflow", { params: { path: { plugin_id: "generate.comfyui-t2i" } } }),
      );
      const mappingWithoutLicence = structuredClone(initialPack.mapping) as Record<string, unknown>;
      delete mappingWithoutLicence.model_license;
      const validateArgs = {
        plugin_id: "generate.comfyui-t2i",
        mapping: mappingWithoutLicence,
        ops: [
          { op: "add_node", node_id: "9", class_type: "LineArtPreprocessor", inputs: { image: ["7", 0], strength: 0.5 } },
          { op: "rewire", node_id: "8", input: "images", from_node: "9", from_slot: 0 },
          {
            op: "set_parameter",
            name: "lineart_strength",
            spec: {
              type: "number",
              title: "Lineart strength",
              description: "Strength of the line-art preprocessor",
              default: 0.5,
              minimum: 0.0,
              maximum: 1.0,
              targets: [{ node: "9", input: "strength" }],
            },
          },
          { op: "set_input", node_id: "1", input: "ckpt_name", value: "animagine.safetensors" },
          { op: "set_input", node_id: "3", input: "text", value: LONG_TEXT },
          RIGHT_TO_LEFT,
          {
            op: "set_parameter",
            name: "checkpoint",
            spec: {
              type: "string",
              title: "Checkpoint Model",
              description: "Checkpoint filename installed in ComfyUI's models/checkpoints folder",
              default: "animagine.safetensors",
              targets: [{ node: "1", input: "ckpt_name" }],
            },
          },
        ],
      };
      const valReply = await turn(page, `tool validate_workflow_edit ${JSON.stringify(validateArgs)}`);
      const staged = JSON.parse(valReply.replace(/^result:\s*/, "")) as {
        ok: boolean;
        proposalId: string;
        workflowHash: string;
        mappingHash: string;
        issues?: unknown[];
      };
      assert.equal(staged.ok, true, `validate_workflow_edit failed: ${JSON.stringify(staged)}`);

      // Propose applying the staged edit — the Assistant dock should show the structured approval card.
      const applyArgs = {
        plugin_id: "generate.comfyui-t2i",
        proposal_id: staged.proposalId,
        workflow_hash: staged.workflowHash,
        mapping_hash: staged.mappingHash,
        note: "Add LineArt preprocessor",
      };
      await send(page, `tool apply_workflow_edit ${JSON.stringify(applyArgs)}`);

      const card = page.getByTestId("workflow-approval");
      await card.waitFor({ timeout: 30_000 });
      assert.match((await page.getByTestId("workflow-approval-target").textContent()) ?? "", /generate\.comfyui-t2i/);
      assert.equal(await page.getByTestId("workflow-approval-validation").getAttribute("data-kind"), "ok");

      // Core-computed plain-language diff is shown.
      const diffText = (await page.getByTestId("workflow-approval-diff").textContent()) ?? "";
      assert.match(diffText, /LineArtPreprocessor/);
      assert.match(diffText, /lineart_strength/);

      // A long value is on the card in full, and wraps instead of leaving the card.
      const long = page.getByTestId("workflow-approval-diff").locator("li").filter({ hasText: LONG_TEXT });
      assert.equal(await long.count(), 1);
      for (const part of [long, page.getByTestId("assistant-log")]) {
        assert.equal(await part.evaluate((el) => el.scrollWidth <= el.clientWidth), true);
      }

      assert.equal(await inOrder(page.getByTestId("workflow-approval-diff").locator("li").filter({ hasText: BETS })), true);

      // The agent's note is labelled as the agent's, outside the core's words.
      assert.match((await page.getByTestId("workflow-approval-agent").textContent()) ?? "", /Written by the agent.*Add LineArt/s);
      assert.doesNotMatch((await page.getByTestId("approval-writes").textContent()) ?? "", /LineArt/);

      // Custom-node warning badge is shown and Always allow is withheld.
      const customBadge = (await page.getByTestId("custom-node-badge").first().textContent()) ?? "";
      assert.match(customBadge, /LineArtPreprocessor/);
      assert.match(customBadge, /comfyui_controlnet_aux/);
      assert.equal(await page.getByTestId("approval-always").count(), 0);

      // Model licence status and unknown-licence warning are shown.
      await page.getByTestId("workflow-licence-unknown-warn").waitFor();

      // Raw JSON diff is collapsed by default and expands on click.
      const rawDetails = page.getByTestId("workflow-approval-raw-diff");
      assert.equal(await rawDetails.evaluate((el: HTMLDetailsElement) => el.open), false);
      await rawDetails.locator("summary").click();
      assert.equal(await rawDetails.evaluate((el: HTMLDetailsElement) => el.open), true);
      const rawText = (await rawDetails.locator("pre").textContent()) ?? "";
      assert.match(rawText, new RegExp(staged.workflowHash));

      // Approve the edit: Fill revision indicator and SettingsForm refresh automatically via plugins.changed.
      await page.getByTestId("approval-allow").click();
      await idle(page);

      await page.getByTestId("workflow-revision-badge").filter({ hasText: "Project override · r0001" }).waitFor({ timeout: 15_000 });
      await page.locator("#plugin-settings-generate_comfyui-t2i_lineart_strength").waitFor({ timeout: 15_000 });
      assert.equal(await page.locator("#plugin-settings-generate_comfyui-t2i_lineart_strength").inputValue(), "0.5");
      await page.getByTestId("workflow-revert-btn").waitFor();

      // Revert workflow in Fill: returns to Bundled workflow and removes the added parameter from SettingsForm.
      await page.getByTestId("workflow-revert-btn").click();
      await page.getByTestId("workflow-revision-badge").filter({ hasText: "Bundled workflow" }).waitFor({ timeout: 15_000 });
      await page.locator("#plugin-settings-generate_comfyui-t2i_lineart_strength").waitFor({ state: "detached", timeout: 15_000 });
      assert.equal(await page.getByTestId("workflow-revert-btn").count(), 0);

      // Close assistant dock for the next test.
      await page.getByTestId("assistant-indicator").click();
    });

    test("opens received-pack trust dialog on untrusted run refusal and from Plugins drawer badge", async () => {
      // Simulate a project received from another machine: write a project-local override of
      // generate.comfyui-t2i directly to <project>/workflows/ without trusting its hashes in user config.
      const proj = await call(env.client.api.GET("/project"));
      const pack = await call(
        env.client.api.GET("/plugins/{plugin_id}/workflow", { params: { path: { plugin_id: "generate.comfyui-t2i" } } }),
      );
      const modifiedWorkflow = structuredClone(pack.workflow) as Record<string, { inputs: Record<string, unknown> }>;
      modifiedWorkflow["6"]!.inputs.steps = 18;
      const { wfHash, mpHash } = await receivePack(proj.folder, "generate.comfyui-t2i", modifiedWorkflow, pack.mapping);

      // Reopen the project so the core discovers the untrusted project-local override.
      // Fill starts over for the new opening, the chosen plugin included. A choice made before that is lost
      //, so wait until the one made here is gone.
      const plugin = page.getByTestId("generate-plugin-select");
      await plugin.selectOption("generate.comfyui-t2i");
      await call(env.client.api.POST("/project/open", { body: { folder: proj.folder } }));
      await page.waitForFunction(() => {
        const select = document.querySelector<HTMLSelectElement>("[data-testid=generate-plugin-select]");
        return select !== null && select.value !== "" && select.value !== "generate.comfyui-t2i";
      });
      await plugin.selectOption("generate.comfyui-t2i");
      await page.getByTestId("fill-untrusted-review").waitFor({ timeout: 15_000 });

      // 1. Clicking Generate is refused as untrusted and automatically opens the confirmation dialog.
      await page.getByTestId("generate-btn").click();
      const dialog = page.getByTestId("plugin-trust-dialog");
      await dialog.waitFor({ timeout: 15_000 });
      await page.getByTestId("trust-overrides-base").waitFor();
      assert.match((await page.getByTestId("trust-summary").textContent()) ?? "", /node/i);
      await page.getByTestId("trust-tier-builtin").waitFor();
      assert.equal(await page.getByTestId("trust-workflow-hash").textContent(), wfHash.slice(0, 12));
      assert.equal(await page.getByTestId("trust-mapping-hash").textContent(), mpHash.slice(0, 12));

      // Cancel without confirming.
      await page.getByTestId("trust-cancel-btn").click();
      await dialog.waitFor({ state: "detached" });

      // 2. Open the Plugins drawer and click the Project override badge -> opens the confirmation dialog.
      await page.getByTestId("plugins-indicator").click();
      const badge = page
        .locator('[data-testid="plugin"][data-plugin-id="generate.comfyui-t2i"]')
        .getByTestId("plugin-override-badge");
      await badge.filter({ hasText: "unconfirmed" }).waitFor();
      await badge.click();
      await dialog.waitFor({ timeout: 15_000 });

      // Confirm the pack using the shown hashes.
      await page.getByTestId("trust-confirm-btn").click();
      await dialog.waitFor({ state: "detached", timeout: 15_000 });

      // Badge no longer says unconfirmed, and Fill's unconfirmed button disappears.
      await badge.filter({ hasNotText: "unconfirmed" }).waitFor({ timeout: 15_000 });
      await page.getByTestId("fill-untrusted-review").waitFor({ state: "detached", timeout: 15_000 });

      // 3. Running Generate now succeeds (not refused as untrusted).
      const beforeJobs = (await call(env.client.api.GET("/jobs"))).jobs.length;
      await page.getByTestId("generate-btn").click();
      for (let i = 0; i < 60; i++) {
        const jobs = (await call(env.client.api.GET("/jobs"))).jobs;
        const gen = jobs.find((j) => j.pluginId === "generate.comfyui-t2i" && j.state === "succeeded");
        if (gen) break;
        if (i === 59) throw new Error(`expected generate.comfyui-t2i job to succeed (before=${beforeJobs}, jobs=${JSON.stringify(jobs)})`);
        await page.waitForTimeout(200);
      }
    });

    test("after an edit in Auto the user confirms the pack once, in Fill and in Arrange", async () => {
      const PACKS = ["generate.comfyui-t2i", "preprocess.mine"] as const;
      const [GENERATE, PREPROCESS] = PACKS;
      const { folder, project } = await call(env.client.api.GET("/project"));
      const pack = await call(env.client.api.GET("/plugins/{plugin_id}/workflow", { params: { path: { plugin_id: GENERATE } } }));
      const mapping = {
        schema_version: 1, id: PREPROCESS, version: "1.0.0", role: "preprocess", name: "Mine", description: "A test pack.", outputs: { nodes: ["8"] },
      };
      await receivePack(folder, PREPROCESS, pack.workflow, mapping);
      await call(env.client.api.POST("/project/open", { body: { folder } }));
      const cut = project.cuts[0]!;
      await call(env.client.api.PUT("/cuts/{cut_id}/preprocess", {
        params: { path: { cut_id: cut.id } },
        body: { steps: [{ pluginId: PREPROCESS, settings: {}, enabled: true }] },
      }));
      const trust = (plugin_id: string) => call(env.client.api.GET("/plugins/{plugin_id}/trust", { params: { path: { plugin_id } } }));
      const { workflowHash, mappingHash } = await trust(PREPROCESS);
      await call(env.client.api.POST("/plugins/{plugin_id}/trust", { params: { path: { plugin_id: PREPROCESS } }, body: { workflowHash, mappingHash } }));
      for (const id of PACKS) assert.equal((await trust(id)).trusted, true, `${id} is confirmed before the edit`);

      for (const id of PACKS) {
        await editInAuto(page, env, id, 31);
        assert.equal((await trust(id)).trusted, false);
      }

      const dialog = page.getByTestId("plugin-trust-dialog");
      const runsOf = async (id: string) => (await call(env.client.api.GET("/jobs"))).jobs.filter((job) => job.pluginId === id);
      const confirmed = async (id: string) => {
        await dialog.waitFor({ timeout: 15_000 });
        assert.equal(await page.getByTestId("trust-plugin-id").textContent(), id);
        assert.deepEqual(await runsOf(id), [], "nothing ran before the answer");
        await page.getByTestId("trust-contents").locator("summary").click(); // the edit no card showed is in here
        await page.getByTestId("trust-contents").getByText(".steps = 31").waitFor();
        await page.getByTestId("trust-confirm-btn").click();
        await dialog.waitFor({ state: "detached", timeout: 15_000 });
      };

      await page.getByTestId("workspace-fill").click();
      await page.getByTestId("generate-plugin-select").selectOption(GENERATE);
      await page.getByTestId("fill-untrusted-review").waitFor({ timeout: 15_000 });
      await page.getByTestId("generate-btn").click();
      await confirmed(GENERATE);
      await page.getByTestId("fill-untrusted-review").waitFor({ state: "detached", timeout: 15_000 });
      await page.getByTestId("generate-btn").click();
      for (let i = 0; i < 75 && !(await runsOf(GENERATE)).some((job) => job.state === "succeeded"); i++) await page.waitForTimeout(200);
      assert.deepEqual((await runsOf(GENERATE)).map((job) => job.state), ["succeeded"]);

      await page.getByTestId("workspace-arrange").click();
      await page.locator(`[data-testid=cut-cell][data-cut-id="${cut.id}"]`).click();
      await page.locator(`[data-testid=preprocess-step][data-plugin-id="${PREPROCESS}"]`).waitFor();
      await page.getByTestId("preprocess-run").click();
      await confirmed(PREPROCESS);
      const answer = page.waitForResponse((r) => r.url().includes("/preprocess/run") && r.request().method() === "POST");
      await page.getByTestId("preprocess-run").click();
      assert.equal((await answer).status(), 200); // admitted; the ComfyUI plugin itself has no preprocess role
      assert.equal((await runsOf(PREPROCESS)).length, 1);
      assert.equal(await dialog.count(), 0);
    });

    test("Retry, Make final and the mask editor ask for the same confirmation after an edit", async () => {
      // A pack of the project for every role here: the built-in one that the fake server can run, with the mask capability.
      const ID = "generate.masked";
      const { folder, project } = await call(env.client.api.GET("/project"));
      const pack = await call(env.client.api.GET("/plugins/{plugin_id}/workflow", { params: { path: { plugin_id: "generate.comfyui-t2i" } } }));
      await receivePack(folder, ID, pack.workflow, { ...pack.mapping, id: ID, capabilities: ["batch", "intent", "mask"] });
      await call(env.client.api.POST("/project/open", { body: { folder } }));
      const { workflowHash, mappingHash } = await call(env.client.api.GET("/plugins/{plugin_id}/trust", { params: { path: { plugin_id: ID } } }));
      await call(env.client.api.POST("/plugins/{plugin_id}/trust", { params: { path: { plugin_id: ID } }, body: { workflowHash, mappingHash } }));
      const [a, b] = project.cuts;
      const jobs = async () => (await call(env.client.api.GET("/jobs"))).jobs.filter((job) => job.pluginId === ID);
      const ended = async (id: string) => {
        for (let i = 0; i < 75; i++) {
          const job = (await jobs()).find((one) => one.id === id)!;
          if (job.state === "failed") throw new Error(`job failed: ${job.error}`);
          if (["succeeded", "cancelled"].includes(job.state)) return job.state;
          await page.waitForTimeout(200);
        }
        throw new Error(`job ${id} did not end`);
      };
      const submit = (more: object = {}) =>
        call(env.client.api.POST("/jobs", {
          body: { pluginId: ID, gap: [a!.id, b!.id], input: { cut_a: a!.src, cut_b: b!.src, prompt: "x" }, seed: 7, useCache: false, ...more },
        }));
      const candidate = await submit();
      assert.equal(await ended(candidate.id), "succeeded");
      const preview = await submit({ stage: "preview", previewSettings: { steps: 5 } });
      assert.equal(await ended(preview.id), "succeeded");
      await call(env.client.api.POST("/jobs/pause"));
      const stopped = await submit();
      await call(env.client.api.POST("/jobs/{job_id}/cancel", { params: { path: { job_id: stopped.id } } }));
      await call(env.client.api.POST("/jobs/resume"));
      assert.equal(await ended(stopped.id), "cancelled");

      const dialog = page.getByTestId("plugin-trust-dialog");
      /** Edits the pack, presses `button` twice: first the dialog comes, and after the answer the run. */
      const asksFirst = async (steps: number, button: Locator, message: Locator, open: () => Promise<void>) => {
        await editInAuto(page, env, ID, steps);
        await open();
        const before = (await jobs()).length;
        await button.click();
        await dialog.waitFor({ timeout: 15_000 });
        assert.equal(await page.getByTestId("trust-plugin-id").textContent(), ID);
        await message.waitFor({ state: "attached" });
        assert.equal((await jobs()).length, before, "nothing ran before the answer");
        await page.getByTestId("trust-confirm-btn").click();
        await dialog.waitFor({ state: "detached", timeout: 15_000 });
        await message.waitFor({ state: "detached", timeout: 15_000 }); // the refusal is no longer true
        await button.click();
        for (let i = 0; i < 50 && (await jobs()).length === before; i++) await page.waitForTimeout(100);
        const after = await jobs();
        assert.equal(after.length, before + 1);
        assert.equal(await dialog.count(), 0);
        for (const job of after) assert.match(await ended(job.id), /succeeded|cancelled/);
      };

      const drawer = page.getByTestId("job-drawer");
      const row = (id: string) => drawer.locator(`[data-testid=job][data-job-id="${id}"]`);
      const refusal = drawer.locator(".banner.error");
      await asksFirst(41, row(stopped.id).getByTestId("job-retry"), refusal, () => page.getByTestId("jobs-indicator").click());
      await asksFirst(42, row(preview.id).getByTestId("job-finalize"), refusal, async () => undefined);
      await drawer.getByLabel("Close").click();

      await asksFirst(43, page.getByTestId("mask-regenerate"), page.getByTestId("mask-error"), async () => {
        await page.getByTestId("workspace-fill").click();
        await page.getByTestId("candidate-item").first().click();
        await page.getByTestId("candidate-mask").click();
        await page.getByTestId("mask-canvas").waitFor();
        await page.getByTestId("mask-plugin-select").selectOption(ID);
        await page.locator("[data-testid=mask-invert]:enabled").click();
      });
      await page.getByTestId("mask-editor").waitFor({ state: "detached" });
    });

    test("the confirmation dialog confirms only the pack it showed", async () => {
      const ID = "generate.changing";
      const params = { path: { plugin_id: ID } };
      const { folder } = await call(env.client.api.GET("/project"));
      const pack = await call(env.client.api.GET("/plugins/{plugin_id}/workflow", { params: { path: { plugin_id: "generate.comfyui-t2i" } } }));
      await receivePack(folder, ID, pack.workflow, { ...pack.mapping, id: ID });
      await call(env.client.api.POST("/project/open", { body: { folder } }));
      const trust = () => call(env.client.api.GET("/plugins/{plugin_id}/trust", { params }));
      const edit = async (steps: number, ...more: object[]) => {
        const ops = [{ op: "set_input", node_id: "6", input: "steps", value: steps }, ...more] as never;
        const { proposalId, workflowHash, mappingHash } = await call(env.client.api.POST("/plugins/{plugin_id}/workflow/validate", { params, body: { ops } }));
        await call(env.client.api.POST("/plugins/{plugin_id}/workflow/apply", { params, body: { proposalId: proposalId!, workflowHash, mappingHash } }));
      };
      const dialog = page.getByTestId("plugin-trust-dialog");
      const confirm = page.getByTestId("trust-confirm-btn");
      const changed = page.getByTestId("trust-changed");
      const hash = () => page.getByTestId("trust-workflow-hash").textContent();
      const steps = (value: number) => page.getByTestId("trust-contents").getByText(`.steps = ${value}`);
      await edit(51, RIGHT_TO_LEFT);
      if (!(await page.getByTestId("plugin").first().isVisible())) await page.getByTestId("plugins-indicator").click();
      const badge = page.locator(`[data-testid="plugin"][data-plugin-id="${ID}"]`).getByTestId("plugin-project-badge");
      await badge.click();
      await page.getByTestId("trust-contents").locator("summary").click();
      await steps(51).waitFor();
      assert.equal(await inOrder(page.getByTestId("trust-contents").locator("li").filter({ hasText: BETS })), true);

      // The pack is edited while the user reads: the dialog stays as it is, says so, and cannot confirm.
      const shown = await hash();
      const place = (await confirm.boundingBox())!;
      await edit(52);
      await changed.waitFor({ timeout: 15_000 });
      assert.equal(await hash(), shown);
      assert.equal(await steps(52).count(), 0);
      assert.equal(await confirm.isDisabled(), true);
      assert.deepEqual(await confirm.boundingBox(), place, "the button did not move");
      await page.mouse.click(place.x + place.width / 2, place.y + place.height / 2);
      await dialog.waitFor();
      assert.equal((await trust()).trusted, false);

      // What was read for an earlier dialog is not shown in the next one, also while the core has not answered yet.
      await page.getByTestId("trust-cancel-btn").click();
      await dialog.waitFor({ state: "detached" });
      const held: (() => void)[] = [];
      let hold = true;
      const url = `**/plugins/${ID}/trust`;
      await page.route(url, async (route) => {
        if (hold && route.request().method() === "GET") await new Promise<void>((resolve) => held.push(resolve));
        await route.continue();
      });
      const release = () => {
        hold = false;
        for (const go of held.splice(0)) go();
      };
      await badge.click();
      await dialog.waitFor();
      for (let i = 0; i < 50 && held.length === 0; i++) await page.waitForTimeout(100);
      assert.equal(held.length > 0, true, "the dialog asks the core again");
      assert.equal(await confirm.count(), 0);
      release();
      await confirm.waitFor();
      assert.equal(await changed.count(), 0);

      // Confirmed before the page heard of an edit: the core refuses the pack that was shown.
      hold = true;
      await edit(53);
      await confirm.click();
      await page.getByTestId("trust-confirm-error").waitFor();
      assert.equal((await trust()).trusted, false);
      release();

      // The user asks for the pack as it is now, and confirms that one.
      await page.getByTestId("trust-show-new").click();
      await changed.waitFor({ state: "detached" });
      assert.equal(await page.getByTestId("trust-confirm-error").count(), 0);
      await page.getByTestId("trust-contents").locator("summary").click();
      await steps(53).waitFor();
      const now = await trust();
      assert.equal(await hash(), now.workflowHash.slice(0, 12));
      await confirm.click();
      await dialog.waitFor({ state: "detached", timeout: 15_000 });
      assert.equal((await trust()).trusted, true);
      await page.unroute(url);
    });
  });
}
