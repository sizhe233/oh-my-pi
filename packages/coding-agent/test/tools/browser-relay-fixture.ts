import * as path from "node:path";
import {
	unpackedExtensionId,
	writeRelayExtension,
} from "@oh-my-pi/pi-coding-agent/tools/browser/relay/extension-files";
import { VERSION } from "@oh-my-pi/pi-utils/dirs";

export interface FixtureRelayExtension {
	dir: string;
	id: string;
	configureProfile(profile: string): Promise<void>;
	dispose(): Promise<void>;
}

/** Use only the disposable test relay port. No native registration, profile edits, or user Chrome instance. */
export async function prepareRelayExtension(root: string, port: number): Promise<FixtureRelayExtension> {
	if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Invalid fixture port");
	const dir = path.join(root, "extension");
	await writeRelayExtension(dir, VERSION);
	const id = await unpackedExtensionId(dir);
	if (!id) throw new Error("Missing extension");
	const background = path.join(dir, "background.js");
	const script = await Bun.file(background).text();
	const prefix = script.match(/^const OMP_INSTALL_VERSION = [^\n]+\nconst OMP_INSTALL_BUILD = [^\n]+\n/)?.[0];
	if (!prefix) throw new Error("Missing build stamp in test extension");
	await Bun.write(
		background,
		prefix + `chrome.storage.local.set({ port: ${port} }).then(() => {\n${script.slice(prefix.length)}\n});\n`,
	);
	return { dir, id, async configureProfile() {}, async dispose() {} };
}
