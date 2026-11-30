import * as nodeFs from "node:fs";
import { relayExtensionFiles } from "@oh-my-pi/pi-coding-agent/tools/browser/relay/extension-files";
import * as fs from "node:fs/promises";
import * as os from "node:os";
import * as path from "node:path";
import { afterAll, describe, expect, it, onTestFinished, spyOn } from "bun:test";
import { ToolError } from "@oh-my-pi/pi-coding-agent/tools/tool-errors";
import { Settings } from "@oh-my-pi/pi-coding-agent/config/settings";
import { disposeAllVmContexts } from "@oh-my-pi/pi-coding-agent/eval/js/context-manager";
import { createBrowserPrelude } from "@oh-my-pi/pi-coding-agent/tools/browser";
import { resolveInitScriptSources } from "@oh-my-pi/pi-coding-agent/tools/browser/open-options";
import { findFreeCdpPort } from "@oh-my-pi/pi-coding-agent/tools/browser/attach";
import { DownloadManager } from "@oh-my-pi/pi-coding-agent/tools/browser/downloads";
import {
	buildHeadlessLaunchArgs,
	closeLaunchedBrowser,
	ensureChromiumExecutable,
	launchHeadlessBrowser,
	loadPuppeteer,
	privateTargetId,
	RENDERER_PRIORITY_ARGS,
	removeUserDataDir,
} from "@oh-my-pi/pi-coding-agent/tools/browser/launch";
import {
	forgetSharedTarget,
	recordSharedTarget,
	type SharedTargetScope,
} from "@oh-my-pi/pi-coding-agent/tools/browser/orphan-registry";
import {
	acquireBrowser,
	type BrowserHandle,
	holdBrowser,
	type PuppeteerBrowserHandle,
	releaseBrowser,
} from "@oh-my-pi/pi-coding-agent/tools/browser/registry";
import { waitForRelayExtension } from "@oh-my-pi/pi-coding-agent/tools/browser/relay/probe";
import { startRelayServer } from "@oh-my-pi/pi-coding-agent/tools/browser/relay/server";
import * as relayOwnedTargets from "@oh-my-pi/pi-coding-agent/tools/browser/relay/owned-targets";
import {
	acquireTab,
	getTab,
	releaseAllTabs,
	releaseTab,
	runInTab,
} from "@oh-my-pi/pi-coding-agent/tools/browser/tab-supervisor";
import type { ToolSession } from "@oh-my-pi/pi-coding-agent/tools/index";
import { ToolAbortError } from "@oh-my-pi/pi-coding-agent/tools/tool-errors";
import type { Browser, Page, Target } from "puppeteer-core";
import { CLAUDE_TRACE_DEBUG_CERT, CLAUDE_TRACE_DEBUG_KEY } from "@oh-my-pi/pi-coding-agent/cli/claude-trace-cli";
import { rejectionOf } from "../helpers/rejection";
import { chromiumAvailable } from "./chromium-probe";
import {
	createDownloadIsolationDiagnostics,
	type DownloadIsolationDiagnostics,
} from "./download-isolation-diagnostics";

async function launchIsolatedRelay(root: string, scope: SharedTargetScope) {
	const port = await findFreeCdpPort();
	const relay = startRelayServer({ port, group: false });
	const extension = path.join(root, "extension");
	const userDataDir = path.join(root, "profile");
	let chrome: Browser | undefined;
	let held: BrowserHandle | undefined;
	let restoreScope: (() => void) | undefined;
	let closing: Promise<void> | undefined;
	const dispose = async () => {
		try {
			if (held) await releaseBrowser(held, { kill: false });
		} finally {
			try {
				if (chrome) await closeLaunchedBrowser({ browser: chrome, userDataDir });
			} finally {
				restoreScope?.();
				relay.stop();
				await fs.rm(root, { recursive: true, force: true });
			}
		}
	};
	const close = () => (closing ??= dispose());
	try {
		const files = await relayExtensionFiles("19.3.0");
		for (const file of ["manifest.json", "options.html", "options.js"]) {
			const text = files[file];
			if (typeof text !== "string") throw new Error("Missing bundled fixture file: " + file);
			await Bun.write(path.join(extension, file), text);
		}
		const bundle = files["background.js"];
		if (typeof bundle !== "string") throw new Error("Missing bundled worker");
		const defaultPort = "var DEFAULT_PORT = 9224;";
		if (!bundle.includes(defaultPort)) throw new Error("Relay extension default port not found");
		await Bun.write(
			path.join(extension, "background.js"),
			bundle.replace(defaultPort, `var DEFAULT_PORT = ${port};`),
		);
		chrome = await (
			await loadPuppeteer()
		).launch({
			executablePath: await ensureChromiumExecutable(),
			headless: true,
			pipe: true,
			userDataDir,
			enableExtensions: true,
			args: [
				"--no-sandbox",
				"--no-first-run",
				"--no-default-browser-check",
				"--use-mock-keychain",
				...RENDERER_PRIORITY_ARGS,
			],
		});
		await chrome.installExtension(extension);
		const cdpUrl = `http://127.0.0.1:${port}`;
		const outcome = await waitForRelayExtension(cdpUrl);
		if (outcome !== "ready") throw new Error(`Relay fixture handshake failed: ${outcome}`);
		const scopeSpy = spyOn(relayOwnedTargets, "relayTargetScope").mockReturnValue(scope);
		restoreScope = () => scopeSpy.mockRestore();
		const handle = await acquireBrowser({ kind: "relay", cdpUrl }, { cwd: root });
		// The fixture is the observer across open, release and rollback. Acquire
		// does not take a reference; the fixture owns exactly this one hold.
		holdBrowser(handle);
		held = handle;
		if (!("browser" in handle)) throw new Error("Expected Puppeteer relay");
		expect(handle.refCount).toBe(1);
		// Also release if caller-side setup fails before reaching its own finally.
		onTestFinished(close);
		return { browser: chrome, handle, close };
	} catch (error) {
		await close();
		throw error;
	}
}

const CHROMIUM_AVAILABLE = await chromiumAvailable();
const tempDirs: string[] = [];

function browserHost(cwd: string = process.cwd(), settings: Record<string, unknown> = {}) {
	const session: ToolSession = {
		cwd,
		hasUI: false,
		getSessionFile: () => null,
		getSessionSpawns: () => "*",
		settings: Settings.isolated({
			// Managed Chromium, whether or not omp's WebKit engine is installed on this machine.
			"browser.webkit": false,
			"browser.enabled": true,
			"browser.headless": true,
			"browser.cmux": false,
			"browser.tern": false,
			"tools.maxTimeout": 0,
			...settings,
		}),
	};
	const prelude = createBrowserPrelude(session);
	return (parameters: unknown, signal?: AbortSignal) =>
		prelude.invoke(parameters, { session, toolCallId: `browser-open-options-${crypto.randomUUID()}`, signal });
}

function returnedValue(result: { details?: unknown }): unknown {
	return result.details && typeof result.details === "object" ? Reflect.get(result.details, "value") : undefined;
}

afterAll(async () => {
	await releaseAllTabs({ kill: true });
	await disposeAllVmContexts();
	await Promise.all(tempDirs.map(dir => fs.rm(dir, { recursive: true, force: true })));
});

describe("browser open options CDP helpers", () => {
	it("adds the per-open launch switches when requested", () => {
		const args = buildHeadlessLaunchArgs({ width: 800, height: 600 }, { insecure: true });
		expect(args).toContain("--hide-scrollbars");
		expect(args).toContain("--ignore-certificate-errors");
		expect(args).toContain("--allow-file-access-from-files");
	});

	it("rejects insecure and a downloads folder on the relay before opening a tab", async () => {
		// No relay listens here, so an option refused only after connecting fails differently, and no test reaches a real one.
		const port = await findFreeCdpPort();
		const host = browserHost(process.cwd(), { "browser.relayUrl": `http://127.0.0.1:${port}` });
		for (const option of [{ insecure: true }, { downloads: "relay-downloads" }]) {
			const name = `relay-option-${crypto.randomUUID()}`;
			const error = await rejectionOf(host({ action: "open", name, app: "relay", ...option }));
			expect(error).toBeInstanceOf(ToolError);
			expect(error).toMatchObject({
				message: expect.stringContaining(
					"downloads" in option ? "cannot choose where Chrome saves downloads" : "Security domain",
				),
			});
			expect(getTab(name)).toBeUndefined();
		}
	});

	it("rejects browser-wide download and certificate overrides before creating a connected worker", async () => {
		const browser = {} as Browser;
		const handle: PuppeteerBrowserHandle = {
			key: `connected-options-${crypto.randomUUID()}`,
			kind: { kind: "connected", cdpUrl: "http://127.0.0.1:1" },
			wsEndpoint: "ws://127.0.0.1:1/unused",
			browser,
			refCount: 1,
			stealth: { browserSession: null, override: null },
		};
		// No browser methods or connection are available: these options must fail in the supervisor.
		for (const option of [{ insecure: true }, { downloadsPath: "/unrequested-downloads" }]) {
			const name = `connected-option-${crypto.randomUUID()}`;
			const error = await rejectionOf(acquireTab(name, handle, { ...option, timeoutMs: 1000 }));
			expect(error).toBeInstanceOf(ToolError);
			expect(error).toMatchObject({
				message: expect.stringMatching("downloadsPath" in option ? /download/i : /insecure|certificate/i),
			});
			expect(getTab(name)).toBeUndefined();
			expect(handle.refCount).toBe(1);
		}
	});

	it("enables file access always and certificate errors only when requested", () => {
		const args = buildHeadlessLaunchArgs({ width: 800, height: 600 });
		expect(args).toContain("--allow-file-access-from-files");
		if (!process.env.PUPPETEER_PROXY_IGNORE_CERT_ERRORS) {
			expect(args).not.toContain("--ignore-certificate-errors");
		}
	});

	it("loads existing init-script files and preserves inline source", async () => {
		const directory = await fs.mkdtemp(path.join(os.tmpdir(), "omp-browser-init-test-"));
		tempDirs.push(directory);
		await Bun.write(path.join(directory, "init.js"), "globalThis.fromFile = true;");
		expect(await resolveInitScriptSources(["init.js", "globalThis.inline = true;"], directory)).toEqual([
			"globalThis.fromFile = true;",
			"globalThis.inline = true;",
		]);
	});

	async function fakeDownloads(
		send: (method: string, params: unknown) => Promise<unknown> = async () => undefined,
		perTab = true,
	) {
		const directory = await fs.mkdtemp(path.join(os.tmpdir(), "omp-browser-download-test-"));
		const elsewhere = await fs.mkdtemp(path.join(os.tmpdir(), "omp-browser-download-test-"));
		tempDirs.push(directory, elsewhere);
		const listeners = new Map<string, (event: unknown) => void>();
		const session = {
			on: (event: string, listener: (event: unknown) => void) => listeners.set(event, listener),
			off: () => undefined,
			send,
			detach: async () => undefined,
		};
		const browser = { target: () => ({ createCDPSession: async () => session }) } as unknown as Browser;
		const page = { frames: () => [{ _id: "frame" }], browserContext: () => ({}) } as unknown as Page;
		const downloads = new DownloadManager(browser, page, "tab", { perTab, pageEvents: false });
		const complete = async (
			guid: unknown,
			filePath: string | undefined,
			suggestedFilename: unknown = "../../report.txt",
		) => {
			await downloads.enable(directory);
			const waiting = downloads.wait();
			await downloads.arming;
			const started = { guid, url: "https://example.com/", suggestedFilename, frameId: "frame" };
			listeners.get("Browser.downloadWillBegin")!(started);
			listeners.get("Browser.downloadProgress")!({ guid, state: "completed", receivedBytes: 5, filePath });
			return (await waiting).path;
		};
		return { directory, elsewhere, downloads, complete };
	}

	it("moves only a file saved under its download GUID, under the last segment of the suggested name", async () => {
		const { directory, elsewhere, complete } = await fakeDownloads();

		const unrelated = path.join(elsewhere, "notes.txt");
		await Bun.write(unrelated, "notes");
		expect(await complete(crypto.randomUUID(), unrelated)).toBe(unrelated);
		expect(await Bun.file(unrelated).text()).toBe("notes");

		const guid = crypto.randomUUID();
		const saved = path.join(elsewhere, guid);
		await Bun.write(saved, "bytes");
		expect(await complete(guid, saved)).toBe(path.join(directory, "report.txt"));
		expect(await Bun.file(path.join(directory, "report.txt")).text()).toBe("bytes");
		expect(await Bun.file(saved).exists()).toBe(false);
	});

	it("leaves a file in place when the peer names it by a GUID that is not a UUID", async () => {
		const { directory, elsewhere, complete } = await fakeDownloads();
		const key = path.join(elsewhere, "id_ed25519");
		await Bun.write(key, "private key");

		expect(await complete("id_ed25519", key)).toBe(key);
		expect(await Bun.file(key).text()).toBe("private key");
		expect(await Bun.file(path.join(directory, "report.txt")).exists()).toBe(false);
	});

	it("leaves a symlink named by a UUID GUID in place", async () => {
		const { directory, elsewhere, complete } = await fakeDownloads();
		const guid = crypto.randomUUID();
		const link = path.join(elsewhere, guid);
		await Bun.write(path.join(elsewhere, "notes.txt"), "notes");
		await fs.symlink(path.join(elsewhere, "notes.txt"), link);

		expect(await complete(guid, link)).toBe(link);
		expect(await fs.readlink(link)).toBe(path.join(elsewhere, "notes.txt"));
		expect(await Bun.file(path.join(directory, "report.txt")).exists()).toBe(false);
	});

	it("leaves a directory named by a UUID GUID in place and fails the wait, since no file was saved", async () => {
		const { directory, elsewhere, complete } = await fakeDownloads();
		const guid = crypto.randomUUID();
		const folder = path.join(elsewhere, guid);
		await Bun.write(path.join(folder, "notes.txt"), "notes");

		const error = await rejectionOf(complete(guid, folder));
		expect(error).toBeInstanceOf(ToolError);
		expect((error as ToolError).message).toContain(`no file is at ${folder} on this machine`);
		expect(await Bun.file(path.join(folder, "notes.txt")).text()).toBe("notes");
		expect(await Bun.file(path.join(directory, "report.txt")).exists()).toBe(false);
	});

	// The wait gives Chromium's rename into place about a second before it fails.
	it("fails the wait on a completed download whose file is not on this machine, as a remote browser's is", async () => {
		const { directory, elsewhere, downloads, complete } = await fakeDownloads(async () => undefined, false);
		const remote = path.join(elsewhere, "report.txt");

		const error = await rejectionOf(complete(crypto.randomUUID(), remote));
		expect(error).toBeInstanceOf(ToolError);
		expect((error as ToolError).message).toContain(`no file is at ${remote} on this machine`);
		expect(downloads.list()).toEqual([]);
		expect(await fs.readdir(directory)).toEqual([]);
	});

	it("keeps a directory named like the download when the rename takes the Windows replacement path", async () => {
		const { directory, elsewhere, complete } = await fakeDownloads();
		const guid = crypto.randomUUID();
		const saved = path.join(elsewhere, guid);
		await Bun.write(saved, "bytes");
		await Bun.write(path.join(directory, "report.txt", "notes.txt"), "notes");
		const rename = spyOn(nodeFs.promises, "rename").mockImplementationOnce(async () => {
			throw Object.assign(new Error("operation not permitted"), { code: "EPERM" });
		});
		try {
			expect(await complete(guid, saved)).toBe(saved);
		} finally {
			rename.mockRestore();
		}
		expect(await Bun.file(path.join(directory, "report.txt", "notes.txt")).text()).toBe("notes");
		expect(await Bun.file(saved).text()).toBe("bytes");
	});

	it("publishes under the suggested name after a transient Windows share lock", async () => {
		const { directory, elsewhere, complete } = await fakeDownloads();
		const guid = crypto.randomUUID();
		const saved = path.join(elsewhere, guid);
		const target = path.join(directory, "report.txt");
		await Bun.write(saved, "download bytes");
		const platform = process.platform;
		Object.defineProperty(process, "platform", { value: "win32", configurable: true });
		const rename = spyOn(nodeFs.promises, "rename").mockImplementationOnce(async () => {
			throw Object.assign(new Error("resource busy or locked"), { code: "EBUSY" });
		});
		try {
			expect(await complete(guid, saved)).toBe(target);
		} finally {
			rename.mockRestore();
			Object.defineProperty(process, "platform", { value: platform, configurable: true });
		}
		expect(await Bun.file(target).text()).toBe("download bytes");
		expect(await Bun.file(saved).exists()).toBe(false);
	});

	it("keeps the same-named file when a cross-device move fails to copy", async () => {
		const { directory, elsewhere, complete } = await fakeDownloads();
		const guid = crypto.randomUUID();
		const saved = path.join(elsewhere, guid);
		await Bun.write(saved, "bytes");
		await Bun.write(path.join(directory, "report.txt"), "earlier report");
		const rename = spyOn(nodeFs.promises, "rename").mockImplementationOnce(async () => {
			throw Object.assign(new Error("cross-device link not permitted"), { code: "EXDEV" });
		});
		const copyFile = spyOn(nodeFs.promises, "copyFile").mockImplementationOnce(async () => {
			throw Object.assign(new Error("i/o error"), { code: "EIO" });
		});
		try {
			expect(await complete(guid, saved)).toBe(saved);
		} finally {
			rename.mockRestore();
			copyFile.mockRestore();
		}
		expect(await Bun.file(path.join(directory, "report.txt")).text()).toBe("earlier report");
		expect(await fs.readdir(directory)).toEqual(["report.txt"]);
	});

	it("reports the moved file when a cross-device move cannot remove the source", async () => {
		const { directory, elsewhere, complete } = await fakeDownloads();
		const guid = crypto.randomUUID();
		const saved = path.join(elsewhere, guid);
		await Bun.write(saved, "bytes");
		await Bun.write(path.join(directory, "report.txt"), "earlier report");
		const rename = spyOn(nodeFs.promises, "rename").mockImplementationOnce(async () => {
			throw Object.assign(new Error("cross-device link not permitted"), { code: "EXDEV" });
		});
		const unlink = spyOn(nodeFs.promises, "unlink").mockImplementationOnce(async () => {
			throw Object.assign(new Error("permission denied"), { code: "EACCES" });
		});
		try {
			expect(await complete(guid, saved)).toBe(path.join(directory, "report.txt"));
		} finally {
			rename.mockRestore();
			unlink.mockRestore();
		}
		expect(await Bun.file(path.join(directory, "report.txt")).text()).toBe("bytes");
		expect(await fs.readdir(directory)).toEqual(["report.txt"]);
	});

	it("keeps real file names and leaves files in place in a browser the user drives", async () => {
		const behaviors: unknown[] = [];
		const { elsewhere, complete } = await fakeDownloads(async (method, params) => {
			if (method === "Browser.setDownloadBehavior") behaviors.push(params);
		}, false);
		const guid = crypto.randomUUID();
		const saved = path.join(elsewhere, "report.txt");
		await Bun.write(saved, "bytes");

		expect(await complete(guid, saved)).toBe(saved);
		expect(await Bun.file(saved).text()).toBe("bytes");
		expect(behaviors.length).toBeGreaterThan(0);
		for (const params of behaviors) expect(params).toMatchObject({ behavior: "allow" });
	});

	it("reports a download whose suggested name is not a string where Chromium saved it", async () => {
		const { elsewhere, complete } = await fakeDownloads();
		const guid = crypto.randomUUID();
		const saved = path.join(elsewhere, guid);
		await Bun.write(saved, "bytes");

		expect(await complete(guid, saved, null)).toBe(saved);
		expect(await Bun.file(saved).text()).toBe("bytes");
	});

	it("rejects the wait when a completed download cannot be read", async () => {
		const { complete } = await fakeDownloads();

		const error = await rejectionOf(complete(42, undefined));
		expect(error).toBeInstanceOf(ToolError);
		expect((error as ToolError).message).toStartWith("Download failed: https://example.com/");
	});

	it("rejects a wait whose signal is already aborted without leaving the enable failure unhandled", async () => {
		const { downloads } = await fakeDownloads(async () => {
			throw new Error("setDownloadBehavior failed");
		});
		const controller = new AbortController();
		controller.abort(new Error("cancelled"));
		expect(await rejectionOf(downloads.wait(controller.signal))).toBe(controller.signal.reason);
		// A second enable runs the same steps, so an enable the wait started has failed by now, inside this test, where
		// Bun fails it if nothing handled the rejection.
		expect(await rejectionOf(downloads.enable())).toBeInstanceOf(Error);
	});

	it("rejects a wait aborted while downloads are being enabled with the caller's reason", async () => {
		const enabling = Promise.withResolvers<void>();
		const { downloads } = await fakeDownloads(() => enabling.promise);
		const controller = new AbortController();
		const waiting = rejectionOf(downloads.wait(controller.signal));
		const reason = new Error("cancelled");
		controller.abort(reason);
		expect(await waiting).toBe(reason);
		enabling.resolve();
	});

	/** A relay tab's downloads: page events on each frame's session, and `OMP.downloadPath` answered by `savedPath`. */
	function fakePageDownloads(savedPath: (guid: string) => Promise<unknown>) {
		const fakeSession = () => {
			const listeners = new Map<string, (event: unknown) => void>();
			return {
				listeners,
				on: (event: string, listener: (event: unknown) => void) => listeners.set(event, listener),
				off: (event: string) => listeners.delete(event),
				send: (_method: string, params: { guid: string }) => savedPath(params.guid),
			};
		};
		const main = { _id: "main", client: fakeSession() };
		const frame = { _id: "frame", client: fakeSession() };
		const frames = [main, frame];
		const pageListeners = new Map<string, () => void>();
		const page = {
			frames: () => frames,
			mainFrame: () => main,
			on: (event: string, listener: () => void) => pageListeners.set(event, listener),
			off: (event: string) => pageListeners.delete(event),
		} as unknown as Page;
		const downloads = new DownloadManager({} as Browser, page, "tab", { perTab: false, pageEvents: true });
		return { downloads, main, frame, frames, pageListeners };
	}

	it("fails the next wait on a relay download whose saved file was not found before any wait", async () => {
		const asked = Promise.withResolvers<void>();
		const { downloads, main } = fakePageDownloads(async () => {
			asked.resolve();
			throw new Error("the omp relay extension in this browser predates download tracking");
		});
		await downloads.start();
		const guid = crypto.randomUUID();
		main.client.listeners.get("Page.downloadWillBegin")!({
			guid,
			url: "https://example.com/r.csv",
			suggestedFilename: "r.csv",
			frameId: "main",
		});
		main.client.listeners.get("Page.downloadProgress")!({ guid, state: "completed", receivedBytes: 5 });
		await asked.promise;
		// Let the lookup's rejection settle before anything waits.
		await Bun.sleep(0);
		const error = await rejectionOf(downloads.wait());
		expect(error).toBeInstanceOf(ToolError);
		expect((error as ToolError).message).toContain("predates download tracking");
		expect(downloads.list()).toEqual([]);
	});

	it("gives waiters relay downloads in the order they ended while a lookup is still out", async () => {
		const saved = path.join(await fs.mkdtemp(path.join(os.tmpdir(), "omp-relay-order-")), "a.csv");
		tempDirs.push(path.dirname(saved));
		await Bun.write(saved, "a");
		const lookup = Promise.withResolvers<unknown>();
		const { downloads, main } = fakePageDownloads(() => lookup.promise);
		await downloads.start();
		const first = downloads.wait();
		const second = rejectionOf(downloads.wait());
		const emit = (event: string, params: object) => main.client.listeners.get(`Page.${event}`)!(params);
		for (const guid of ["a", "b"]) {
			emit("downloadWillBegin", {
				guid,
				url: `https://example.com/${guid}.csv`,
				suggestedFilename: guid,
				frameId: "main",
			});
		}
		emit("downloadProgress", { guid: "a", state: "completed", receivedBytes: 1 });
		emit("downloadProgress", { guid: "b", state: "canceled", receivedBytes: 0 });
		lookup.resolve({ filePath: saved });
		expect((await first).path).toBe(saved);
		expect(String(await second)).toContain("Download canceled: https://example.com/b.csv");
	});

	it("stops hearing a relay frame's session once the frame detaches", async () => {
		const { downloads, frame, frames, pageListeners } = fakePageDownloads(async () => ({}));
		await downloads.start();
		expect([...frame.client.listeners.keys()]).toEqual(["Page.downloadWillBegin", "Page.downloadProgress"]);
		frames.pop();
		pageListeners.get("framedetached")!();
		expect(frame.client.listeners.size).toBe(0);
		await downloads.close();
		expect(pageListeners.size).toBe(0);
	});
});

describe.skipIf(!CHROMIUM_AVAILABLE)("browser open options", () => {
	it.each([false, true])(
		"rejects relay download tracking without changing user download names before and after recycle (ownsPage=%s)",
		async ownsPage => {
			// This is an independent, disposable Chromium fixture. Its CDP observer alone
			// seeds a download folder. The relay-kind worker must never set or disclose one.
			const root = await fs.mkdtemp(path.join(os.tmpdir(), "omp-relay-download-policy-"));
			const directory = path.join(root, "user-downloads");
			await fs.mkdir(directory);
			const scope: SharedTargetScope = {
				projectDir: root,
				runtimeDir: root,
				daemonName: "relay-download",
			};
			const name = `relay-download-${crypto.randomUUID()}`;
			const { browser, handle, close } = await launchIsolatedRelay(root, scope);
			const session: ToolSession = {
				cwd: root,
				hasUI: false,
				getSessionFile: () => null,
				getSessionSpawns: () => "*",
				settings: Settings.isolated({ "browser.enabled": true, "tools.maxTimeout": 0 }),
			};
			const server = Bun.serve({
				hostname: "127.0.0.1",
				port: 0,
				fetch(request) {
					const url = new URL(request.url);
					if (url.pathname === "/file") {
						const filename = url.searchParams.get("name")!;
						return new Response(filename, {
							headers: {
								"content-type": "application/octet-stream",
								"content-disposition": `attachment; filename="${filename}"`,
							},
						});
					}
					return new Response(
						`<title>${name}</title><a id="download" href="/file?name=fixture.txt">download</a>`,
						{
							headers: { "content-type": "text/html" },
						},
					);
				},
			});
			const observer = await browser.target().createCDPSession();
			try {
				await observer.send("Browser.setDownloadBehavior", {
					behavior: "allow",
					downloadPath: directory,
					eventsEnabled: true,
				});
				const adopted = await browser.newPage();
				await adopted.goto(server.url.href);
				const userPage = await browser.newPage();
				await userPage.goto(server.url.href);
				await userPage.evaluate('document.title = "unrelated user page";');
				const { tab } = await acquireTab(name, handle, {
					url: server.url.href,
					target: ownsPage ? undefined : name,
					ownerSessionId: "relay-download-policy-session",
					timeoutMs: 15_000,
				});
				if (tab.backend !== "worker") throw new Error("Expected a relay worker");
				expect(tab.ownsPage).toBe(ownsPage);
				const targetId = tab.targetId;
				for (const phase of ["initial", "recycled"] as const) {
					if (phase === "recycled") {
						const previousWorker = tab.worker;
						expect(previousWorker.mode).toBe("worker");
						expect(
							await rejectionOf(
								runInTab(name, {
									code: "await Promise.withResolvers().promise;",
									timeoutMs: 5_000,
									session,
								}),
							),
						).toMatchObject({
							message: expect.stringContaining("Browser code execution timed out after "),
						});
						expect(getTab(name)).toBe(tab);
						expect(tab.state).toBe("alive");
						expect(tab.worker).not.toBe(previousWorker);
						expect(tab.targetId).toBe(targetId);
						expect(tab.ownsPage).toBe(ownsPage);
					}
					for (const code of [
						"return await tab.waitForDownload({ timeout: 1000 });",
						"return await tab.downloads();",
					]) {
						expect(await rejectionOf(runInTab(name, { code, timeoutMs: 5_000, session }))).toMatchObject({
							message: expect.stringContaining("Download tracking is not supported through the browser relay"),
						});
					}
					// Independent fixture CDP drives the unrelated page, not the rejected worker API.
					const filename = `user-${phase}.txt`;
					await userPage.evaluate(`{
						const link = document.querySelector("#download");
						link.href = ${JSON.stringify(`/file?name=${filename}`)};
						link.click();
					}`);
					const savedPath = path.join(directory, filename);
					let savedText: string | undefined;
					for (let attempt = 0; attempt < 200; attempt++) {
						try {
							savedText = await fs.readFile(savedPath, "utf8");
						} catch (error) {
							if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
						}
						if (savedText === filename) break;
						await Bun.sleep(25);
					}
					expect(await Bun.file(savedPath).exists()).toBe(true);
					expect(savedText).toBe(filename);
					// A worker switching the browser to allowAndName would leave an unrenamed UUID.
				}
				await releaseTab(name, { kill: false });
				expect(adopted.isClosed()).toBe(false);
				expect(userPage.isClosed()).toBe(false);
				const remaining = handle.browser.targets().map(target => privateTargetId(target));
				expect(remaining.includes(targetId)).toBe(!ownsPage);
				expect(handle.refCount).toBe(1);
			} finally {
				try {
					await releaseTab(name, { kill: false });
				} finally {
					await observer.detach().catch(() => undefined);
					await server.stop(true);
					await close();
				}
			}
		},
		60_000,
	);

	it.each([
		["failure", false],
		["failure", true],
		["cancellation", false],
		["cancellation", true],
	] as const)(
		"rolls back a relay open after %s, closing only its owned target (ownsTarget=%s)",
		async (outcome, ownsTarget) => {
			// Real Chromium and workers exercise attach-mode ownership through post-init
			// navigation. The disposable extension exercises actual claim and close acknowledgement.
			const root = await fs.mkdtemp(path.join(os.tmpdir(), "omp-relay-open-rollback-"));
			const scope: SharedTargetScope = {
				projectDir: root,
				runtimeDir: root,
				daemonName: "relay-open",
			};
			const name = `relay-rollback-${crypto.randomUUID()}`;
			const { browser, handle, close } = await launchIsolatedRelay(root, scope);
			const requested = Promise.withResolvers<void>();
			const answer = Promise.withResolvers<void>();
			const server = Bun.serve({
				port: 0,
				async fetch() {
					requested.resolve();
					await answer.promise;
					return new Response("<title>late</title>", { headers: { "content-type": "text/html" } });
				},
			});
			const url = server.url.href;
			if (outcome === "failure") await server.stop(true);
			const controller = new AbortController();
			const ownershipFile = Bun.file(path.join(root, `${scope.daemonName}.targets`, `${process.pid}.json`));
			const ownedTargets = async (): Promise<string[]> => {
				// Join the registry's write chain before reading a fire-and-forget update.
				const probe = `probe-${crypto.randomUUID()}`;
				await recordSharedTarget(scope, probe);
				const record: { targets: string[] } = await ownershipFile.json();
				await forgetSharedTarget(scope, probe);
				return record.targets.filter(id => id !== probe);
			};
			try {
				const borrowed = await browser.newPage();
				await borrowed.goto(`data:text/html,<title>${name}</title>`);
				const client = await browser.target().createCDPSession();
				const pageTargets = async () =>
					(await client.send("Target.getTargets")).targetInfos
						.filter(target => target.type === "page")
						.map(target => target.targetId)
						.sort();
				const before = await pageTargets();
				const created: Target[] = [];
				browser.on("targetcreated", target => {
					if (target.type() === "page") created.push(target);
				});
				const open = rejectionOf(
					acquireTab(name, handle, {
						url,
						target: ownsTarget ? undefined : name,
						signal: controller.signal,
						timeoutMs: 15_000,
					}),
				);
				if (outcome === "cancellation") {
					await Promise.race([
						requested.promise,
						open.then(error => {
							throw error;
						}),
					]);
					const navigating = getTab(name);
					if (!navigating) throw new Error("Expected the navigating relay tab to be registered");
					expect(navigating.state).toBe("alive");
					expect(await ownedTargets()).toEqual(ownsTarget ? [navigating.targetId] : []);
					controller.abort();
				}
				const error = await open;
				if (outcome === "cancellation") expect(error).toBeInstanceOf(ToolAbortError);
				else
					expect(error).toMatchObject({
						message: expect.stringContaining("net::ERR_CONNECTION_REFUSED"),
					});
				expect(getTab(name)).toBeUndefined();
				expect(created).toHaveLength(ownsTarget ? 1 : 0);
				expect(await pageTargets()).toEqual(before);
				expect(borrowed.isClosed()).toBe(false);
				expect(handle.refCount).toBe(1);
				expect(await ownedTargets()).toEqual([]);
				await client.detach();
			} finally {
				controller.abort();
				answer.resolve();
				try {
					await releaseTab(name, { kill: false });
					await ownedTargets();
				} finally {
					await server.stop(true);
					await close();
				}
			}
		},
		30_000,
	);

	it("applies open and runtime init scripts across navigations", async () => {
		const invoke = browserHost();
		const name = `init-${crypto.randomUUID()}`;
		await invoke({
			action: "open",
			name,
			url: "data:text/html,<title>first</title>",
			init_scripts: ["globalThis.__omp_init = (globalThis.__omp_init || 0) + 1"],
		});
		expect(
			returnedValue(
				await invoke({
					action: "run",
					name,
					code: "return await tab.evaluate(() => globalThis.__omp_init);",
				}),
			),
		).toBe(1);
		expect(
			returnedValue(
				await invoke({
					action: "run",
					name,
					code: "await tab.goto('data:text/html,<title>second</title>'); return await tab.evaluate(() => globalThis.__omp_init);",
				}),
			),
		).toBe(1);
		const added = returnedValue(
			await invoke({
				action: "call",
				name,
				chain: [{ method: "addInitScript", args: ["globalThis.__omp_runtime = 42"] }],
			}),
		) as { id: string };
		expect(typeof added.id).toBe("string");
		expect(
			returnedValue(
				await invoke({
					action: "run",
					name,
					code: "await tab.goto('data:text/html,<title>third</title>'); return await tab.evaluate(() => globalThis.__omp_runtime);",
				}),
			),
		).toBe(42);
		expect(
			returnedValue(await invoke({ action: "call", name, chain: [{ method: "initScripts", args: [] }] })),
		).toEqual(
			expect.arrayContaining([
				expect.objectContaining({ id: added.id, source: expect.stringContaining("__omp_runtime") }),
			]),
		);
		await invoke({
			action: "call",
			name,
			chain: [{ method: "removeInitScript", args: [added.id] }],
		});
		expect(
			returnedValue(
				await invoke({
					action: "run",
					name,
					code: "await tab.goto('data:text/html,<title>fourth</title>'); return await tab.evaluate(() => globalThis.__omp_runtime);",
				}),
			),
		).toBeUndefined();
	});

	it("overrides navigator and request user agents", async () => {
		const seen = Promise.withResolvers<string>();
		const server = Bun.serve({
			port: 0,
			fetch(request) {
				seen.resolve(request.headers.get("user-agent") ?? "");
				return new Response("<title>ua</title>", { headers: { "content-type": "text/html" } });
			},
		});
		try {
			const invoke = browserHost();
			const name = `ua-${crypto.randomUUID()}`;
			await invoke({ action: "open", name, url: server.url.href, user_agent: "omp-open-options/1.0" });
			expect(
				returnedValue(
					await invoke({
						action: "run",
						name,
						code: "return await tab.evaluate(() => navigator.userAgent);",
					}),
				),
			).toBe("omp-open-options/1.0");
			expect(await seen.promise).toBe("omp-open-options/1.0");
		} finally {
			server.stop(true);
		}
	});

	it("accepts an untrusted certificate only for an owned tab, across recycle, and restores checks on close", async () => {
		const serveUntrusted = () =>
			Bun.serve({
				port: 0,
				tls: { cert: CLAUDE_TRACE_DEBUG_CERT, key: CLAUDE_TRACE_DEBUG_KEY },
				fetch: () => new Response("<title>untrusted</title>", { headers: { "content-type": "text/html" } }),
			});
		const server = serveUntrusted();
		// Fresh origins after the recycle and after close: Chromium reuses an accepted connection to an origin.
		const recycled = serveUntrusted();
		const later = serveUntrusted();
		// Independent fixture launch omits process-wide certificate overrides. Only an
		// explicitly OMP-owned worker may install the temporary tab-scoped override.
		const { browser, wsEndpoint, userDataDir } = await launchHeadlessBrowser({ headless: true });
		const name = `tls-${crypto.randomUUID()}`;
		const session: ToolSession = {
			cwd: process.cwd(),
			hasUI: false,
			getSessionFile: () => null,
			getSessionSpawns: () => "*",
			settings: Settings.isolated({ "browser.enabled": true, "tools.maxTimeout": 0 }),
		};
		const handle: PuppeteerBrowserHandle = {
			key: name,
			kind: { kind: "headless", headless: true },
			browser,
			wsEndpoint,
			refCount: 1,
			stealth: { browserSession: null, override: null },
		};
		const run = (code: string) => runInTab(name, { code, timeoutMs: 15_000, session });
		try {
			const [page] = await browser.pages();
			if (!page) throw new Error("Expected the launched browser to expose a page");
			// The same override on an external connected endpoint is explicitly refused.
			const invoke = browserHost();
			expect(
				await rejectionOf(
					invoke({
						action: "open",
						name: `${name}-connected`,
						app: `http://${new URL(wsEndpoint).host}`,
						insecure: true,
					}),
				),
			).toMatchObject({ message: expect.stringMatching(/insecure|certificate/i) });
			expect(getTab(`${name}-connected`)).toBeUndefined();
			const { tab: opened } = await acquireTab(name, handle, {
				url: server.url.href,
				insecure: true,
				timeoutMs: 15_000,
			});
			if (opened.backend !== "worker") throw new Error("Expected an owned worker tab");
			expect(opened.ownsPage).toBe(true);
			expect((await run("await tab.reload(); return await tab.title();")).returnValue).toBe("untrusted");
			const worker = opened.worker;
			const endWorker = `const err = new Error("library-internal");
err.stack = "Error: library-internal\\n    at #onFileChooser (puppeteer/Page.js:1:1)";
Promise.reject(err);
await Promise.withResolvers().promise;`;
			expect(await rejectionOf(run(endWorker))).toMatchObject({
				message: expect.stringContaining("the tab is being reattached"),
			});
			const tab = getTab(name);
			if (tab?.backend !== "worker") throw new Error("Expected a worker tab");
			expect(await tab.workerRecovery).toBe(true);
			expect(tab.worker).not.toBe(worker);
			expect(
				(await run(`await tab.goto(${JSON.stringify(recycled.url.href)}); return await tab.title();`)).returnValue,
			).toBe("untrusted");
			await releaseTab(name, { kill: false });
			expect(browser.targets().some(target => target === page.target())).toBe(true);
			expect(page.isClosed()).toBe(false);
			expect(await rejectionOf(page.goto(later.url.href))).toMatchObject({
				message: expect.stringContaining("net::ERR_CERT_AUTHORITY_INVALID"),
			});
		} finally {
			await releaseTab(name, { kill: false });
			server.stop(true);
			recycled.stop(true);
			later.stop(true);
			await closeLaunchedBrowser({ browser, userDataDir });
			if (userDataDir) await removeUserDataDir(userDataDir);
		}
	}, 30_000);

	it("reports an open on one line, naming the page only when it is not the requested URL", async () => {
		const server = Bun.serve({
			port: 0,
			fetch(request) {
				const { pathname } = new URL(request.url);
				if (pathname === "/moved") return Response.redirect(new URL("/landed", request.url).href, 302);
				const title = pathname === "/landed" ? "Landed" : "Requested page";
				return new Response(`<title>${title}</title>`, { headers: { "content-type": "text/html" } });
			},
		});
		try {
			const invoke = browserHost();
			const name = `one-line-${crypto.randomUUID()}`;

			const first = await invoke({ action: "open", name, url: server.url.origin });
			const opened = first.content.map(part => (part.type === "text" ? part.text : "")).join("\n");
			expect(opened).toMatch(new RegExp(`^Opened tab "${name}" on [^\\n]+, titled "Requested page"$`));
			expect(opened).not.toContain(", at http");

			const landed = new URL("/landed", server.url).href;
			const second = await invoke({ action: "open", name, url: new URL("/moved", server.url).href });
			const reused = second.content.map(part => (part.type === "text" ? part.text : "")).join("\n");
			expect(reused).toBe(reused.split("\n")[0]);
			expect(reused).toStartWith(`Reused tab "${name}" on `);
			expect(reused).toEndWith(`, at ${landed}, titled "Landed"`);

			const adopted = await invoke({ action: "open", name });
			const withoutUrl = adopted.content.map(part => (part.type === "text" ? part.text : "")).join("\n");
			expect(withoutUrl).toEndWith(`, at ${landed}, titled "Landed"`);
		} finally {
			server.stop(true);
		}
	});

	it("closes the tab its open created when the navigation fails outright, but keeps a reused one", async () => {
		const refused = Bun.serve({ port: 0, fetch: () => new Response("") });
		const url = refused.url.href;
		refused.stop(true);
		const invoke = browserHost();
		const tabNames = async () =>
			(returnedValue(await invoke({ action: "tabs" })) as Array<{ name: string }>).map(tab => tab.name);
		const name = `refused-${crypto.randomUUID()}`;
		const keptNote = `browser.tab(${JSON.stringify(name)})`;

		const fresh = await rejectionOf(invoke({ action: "open", name, url }));
		expect(fresh).toMatchObject({ message: expect.stringContaining("net::ERR_CONNECTION_REFUSED") });
		expect(fresh).not.toMatchObject({ message: expect.stringContaining(keptNote) });
		expect(getTab(name)).toBeUndefined();
		expect(await tabNames()).not.toContain(name);

		await invoke({ action: "open", name, url: "data:text/html,<title>kept</title>" });
		expect(await rejectionOf(invoke({ action: "open", name, url }))).toMatchObject({
			message: expect.stringContaining(keptNote),
		});
		expect(getTab(name)?.state).toBe("alive");
		expect(await tabNames()).toContain(name);
	});

	it("closes the tab its open created when the open is cancelled during navigation", async () => {
		const requested = Promise.withResolvers<void>();
		const answer = Promise.withResolvers<void>();
		const server = Bun.serve({
			port: 0,
			async fetch() {
				requested.resolve();
				// Held until after the cancel, so the navigation is still pending then.
				await answer.promise;
				return new Response("<title>late</title>", { headers: { "content-type": "text/html" } });
			},
		});
		try {
			const invoke = browserHost();
			const name = `cancelled-${crypto.randomUUID()}`;
			const controller = new AbortController();
			const open = rejectionOf(invoke({ action: "open", name, url: server.url.href }, controller.signal));
			await requested.promise;
			const cancelled = getTab(name);
			expect(cancelled?.state).toBe("alive");
			controller.abort();
			expect(await open).toBeInstanceOf(ToolAbortError);
			// A cancelled run may only unwind once the pending document answers.
			answer.resolve();
			// Opens of one name run in order, so this one starts after the
			// cancelled open finished unwinding, and finds no tab to reuse.
			const reopened = await invoke({ action: "open", name });
			expect(reopened.content).toEqual([
				expect.objectContaining({ text: expect.stringMatching(/^Opened tab [^\n]+, at about:blank$/) }),
			]);
			expect(getTab(name)).not.toBe(cancelled);
		} finally {
			server.stop(true);
		}
	}, 20_000);

	it("saves each tab's downloads into its own downloads directory, also after another tab closes", async () => {
		let served = 0;
		let diagnostics: DownloadIsolationDiagnostics | undefined;
		let phase = "setup";
		let primaryFailure = false;
		const gateReached = Promise.withResolvers<void>();
		const gateOpened = Promise.withResolvers<void>();
		const server = Bun.serve({
			port: 0,
			async fetch(request) {
				const url = new URL(request.url);
				const tab = url.searchParams.get("tab");
				if (url.pathname === "/gate") {
					gateReached.resolve();
					await gateOpened.promise;
					return new Response("open");
				}
				if (url.pathname === "/file") {
					const sequence = ++served;
					try {
						diagnostics?.recordRequest(sequence, tab);
					} catch {}
					return new Response(`tab ${tab}, download ${sequence}\n`, {
						headers: {
							"content-type": "application/octet-stream",
							"content-disposition": 'attachment; filename="fixture.bin"',
						},
					});
				}
				return new Response(`<a id="download" href="/file?tab=${tab}">download</a>`, {
					headers: { "content-type": "text/html" },
				});
			},
		});
		const first = await fs.mkdtemp(path.join(os.tmpdir(), "omp-browser-download-test-"));
		const second = await fs.mkdtemp(path.join(os.tmpdir(), "omp-browser-download-test-"));
		tempDirs.push(first, second);
		try {
			diagnostics = createDownloadIsolationDiagnostics({ first, second });
			const invoke = browserHost();
			const download = async (name: string, beforeClick = "") =>
				returnedValue(
					await invoke({
						action: "run",
						name,
						code: [
							"const pending = tab.waitForDownload({ timeout: 5000 });",
							beforeClick,
							"await tab.evaluate(() => document.querySelector('#download').click());",
							"return await pending;",
						].join("\n"),
					}),
				) as { path: string };
			const firstTab = `download-${crypto.randomUUID()}`;
			const secondTab = `download-${crypto.randomUUID()}`;
			phase = "open-first";
			await invoke({ action: "open", name: firstTab, url: `${server.url.href}?tab=first`, downloads: first });

			// `tab.title()` waits until the first tab's wait has pointed the browser's download folder at its own; the
			// second tab then opens and points it at its own before the first tab's download starts.
			const gate = JSON.stringify(`${server.url.href}gate`);
			const firstDownload = download(firstTab, `await tab.title(); await fetch(${gate});`);
			phase = "wait-first-gate";
			await gateReached.promise;
			phase = "open-second";
			await invoke({ action: "open", name: secondTab, url: `${server.url.href}?tab=second`, downloads: second });
			gateOpened.resolve();
			phase = "first-download";
			const firstResult = await firstDownload;
			try {
				diagnostics.recordCompletedPath(firstResult.path);
			} catch {}
			expect(firstResult.path).toBe(path.join(first, "fixture.bin"));
			expect(await Bun.file(path.join(first, "fixture.bin")).text()).toBe("tab first, download 1\n");
			phase = "first-complete-second-empty";
			expect(await fs.readdir(second)).toEqual([]);

			phase = "second-download";
			expect((await download(secondTab)).path).toBe(path.join(second, "fixture.bin"));
			expect(await Bun.file(path.join(second, "fixture.bin")).text()).toBe("tab second, download 2\n");

			phase = "close-second";
			await invoke({ action: "close", name: secondTab });
			phase = "first-download-after-second-close";
			expect((await download(firstTab)).path).toBe(path.join(first, "fixture.bin"));
			expect(await Bun.file(path.join(first, "fixture.bin")).text()).toBe("tab first, download 3\n");
		} catch (error) {
			primaryFailure = true;
			try {
				console.error(`[browser-download-isolation] ${JSON.stringify(await diagnostics?.capture(phase))}`);
			} catch {}
			throw error;
		} finally {
			gateOpened.resolve();
			try {
				await server.stop(true);
			} catch (cleanupError) {
				if (!primaryFailure) throw cleanupError;
				try {
					console.error("[browser-download-isolation-cleanup] server-stop-failed; original failure retained");
				} catch {}
			}
		}
	}, 20_000);

	it("saves a download started inside the tab's iframe into the tab's downloads directory", async () => {
		const payload = new TextEncoder().encode("download payload\n");
		const server = Bun.serve({
			port: 0,
			fetch(request) {
				const { pathname } = new URL(request.url);
				if (pathname === "/file") {
					return new Response(payload, {
						headers: {
							"content-type": "application/octet-stream",
							"content-disposition": 'attachment; filename="fixture.bin"',
						},
					});
				}
				const body =
					pathname === "/frame" ? '<a id="download" href="/file">download</a>' : '<iframe src="/frame"></iframe>';
				return new Response(body, { headers: { "content-type": "text/html" } });
			},
		});
		const directory = await fs.mkdtemp(path.join(os.tmpdir(), "omp-browser-download-test-"));
		tempDirs.push(directory);
		try {
			const invoke = browserHost();
			const name = `download-${crypto.randomUUID()}`;
			await invoke({ action: "open", name, url: server.url.href, wait_until: "load", downloads: directory });
			const download = returnedValue(
				await invoke({
					action: "run",
					name,
					code: [
						"const pending = tab.waitForDownload({ timeout: 3000 });",
						"await tab.evaluate(() => document.querySelector('iframe').contentDocument.querySelector('#download').click());",
						"return await pending;",
					].join("\n"),
				}),
			) as { path: string };
			expect(download.path).toBe(path.join(directory, "fixture.bin"));
			expect(new Uint8Array(await Bun.file(download.path).arrayBuffer())).toEqual(payload);
		} finally {
			server.stop(true);
		}
	});

	it("waits for a completed download and records its bytes", async () => {
		const payload = new TextEncoder().encode("download payload\n");
		const server = Bun.serve({
			port: 0,
			fetch(request) {
				if (new URL(request.url).pathname === "/file") {
					return new Response(payload, {
						headers: {
							"content-type": "application/octet-stream",
							"content-disposition": 'attachment; filename="fixture.bin"',
						},
					});
				}
				return new Response('<a id="download" href="/file">download</a>', {
					headers: { "content-type": "text/html" },
				});
			},
		});
		const directory = await fs.mkdtemp(path.join(os.tmpdir(), "omp-browser-download-test-"));
		tempDirs.push(directory);
		try {
			const invoke = browserHost();
			const name = `download-${crypto.randomUUID()}`;
			await invoke({ action: "open", name, url: server.url.href, downloads: directory });
			const download = returnedValue(
				await invoke({
					action: "run",
					name,
					code: [
						"const pending = tab.waitForDownload({ timeout: 5000 });",
						"await tab.evaluate(() => document.querySelector('#download').click());",
						"return await pending;",
					].join("\n"),
				}),
			) as { path: string; suggestedFilename: string; url: string; bytes: number };
			expect(download.path).toBe(path.join(directory, "fixture.bin"));
			expect(download.suggestedFilename).toBe("fixture.bin");
			expect(download.url).toBe(`${server.url.href}file`);
			expect(download.bytes).toBe(payload.byteLength);
			expect(new Uint8Array(await Bun.file(download.path).arrayBuffer())).toEqual(payload);
			expect(
				returnedValue(await invoke({ action: "call", name, chain: [{ method: "downloads", args: [] }] })),
			).toEqual([download]);
		} finally {
			server.stop(true);
		}
	});

	it("tracks a download started right after waitForDownload on a tab opened without a downloads directory", async () => {
		const payload = new TextEncoder().encode("download payload\n");
		const server = Bun.serve({
			port: 0,
			fetch(request) {
				if (new URL(request.url).pathname === "/file") {
					return new Response(payload, {
						headers: {
							"content-type": "application/octet-stream",
							"content-disposition": 'attachment; filename="fixture.bin"',
						},
					});
				}
				return new Response('<a id="download" href="/file">download</a>', {
					headers: { "content-type": "text/html" },
				});
			},
		});
		try {
			const invoke = browserHost();
			const name = `download-${crypto.randomUUID()}`;
			await invoke({ action: "open", name, url: server.url.href });
			const download = returnedValue(
				await invoke({
					action: "run",
					name,
					code: [
						"const pending = tab.waitForDownload({ timeout: 3000 });",
						"await tab.evaluate(() => document.querySelector('#download').click());",
						"return await pending;",
					].join("\n"),
				}),
			) as { path: string; bytes: number };
			tempDirs.push(path.dirname(download.path));
			expect(path.dirname(download.path)).toStartWith(path.join(os.tmpdir(), "omp-downloads-"));
			expect(download.bytes).toBe(payload.byteLength);
			expect(new Uint8Array(await Bun.file(download.path).arrayBuffer())).toEqual(payload);
		} finally {
			server.stop(true);
		}
	});

	it("answers a click beside a direct waitForDownload with a run that downloads the file", async () => {
		const invoke = browserHost();
		const name = `download-busy-${crypto.randomUUID()}`;
		const link = '<a id="export" href="data:text/plain,export payload" download="export.txt">export</a>';
		await invoke({ action: "open", name, url: `data:text/html,${encodeURIComponent(link)}` });
		const tab = getTab(name);
		if (!tab) throw new Error("Expected the opened tab");
		// The wait holds the tab a few host awaits after its call starts.
		const holding = Promise.withResolvers<void>();
		const register = tab.pending.set.bind(tab.pending);
		const registered = spyOn(tab.pending, "set").mockImplementation((id, run) => {
			holding.resolve();
			return register(id, run);
		});
		const stopWaiting = new AbortController();
		let refused: unknown;
		try {
			const waiting = invoke(
				{ action: "call", name, chain: [{ method: "waitForDownload", args: [] }] },
				stopWaiting.signal,
			).catch(() => undefined);
			await holding.promise;
			registered.mockRestore();
			refused = await rejectionOf(invoke({ action: "call", name, chain: [{ method: "click", args: ["#export"] }] }));
			stopWaiting.abort();
			await waiting;
		} finally {
			registered.mockRestore();
		}
		// The refusal's own run, as an agent would paste it.
		const code = /tab\.run\("(.+)"\)$/.exec(refused instanceof Error ? refused.message : "")?.[1];
		if (!code) throw new Error(`Expected a tab.run to paste in: ${String(refused)}`);
		const download = returnedValue(await invoke({ action: "run", name, code })) as { path: string };
		tempDirs.push(path.dirname(download.path));
		expect(await Bun.file(download.path).text()).toBe("export payload");
	});
});

describe("buildHeadlessLaunchArgs window placement", () => {
	const OFFSCREEN = "--window-position=-10000,-10000";
	const vp = { width: 800, height: 600 };

	it("moves only the Windows headless window off-screen", () => {
		expect(buildHeadlessLaunchArgs(vp, { headless: true, platform: "win32" })).toContain(OFFSCREEN);
		expect(buildHeadlessLaunchArgs(vp, { headless: false, platform: "win32" })).not.toContain(OFFSCREEN);
		expect(buildHeadlessLaunchArgs(vp, { headless: true, platform: "linux" })).not.toContain(OFFSCREEN);
		expect(buildHeadlessLaunchArgs(vp, { headless: true, platform: "darwin" })).not.toContain(OFFSCREEN);
	});
});
