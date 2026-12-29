/**
 * Writes the files in this folder with the Node server (cli-server-node at commit 4f93a08e): the Python server must read them (tests/test_node_written_files.py).
 *
 * Throwaway script, run from a temporary folder outside both repositories:
 *   T=$(mktemp -d); git -C <cli-server-node> archive 4f93a08e | tar -x -C $T
 *   mkdir $T/node_modules; link every entry of <cli-server-node>/node_modules into it except @qodalis;
 *   mkdir $T/node_modules/@qodalis; ln -s $T/packages/abstractions $T/node_modules/@qodalis/cli-server-abstractions
 *   (cd $T/packages/abstractions && tsc -p .)           # builds the abstractions of that commit
 *   cp generate-node-written.ts $T/ && (cd $T && node_modules/.bin/tsx generate-node-written.ts <output folder>)
 *
 * Demo values only: the master key is 32 bytes of 0x07, the passphrase and every secret value are made up for this fixture.
 */
import * as fs from 'node:fs';
import * as path from 'node:path';
import type { CliSecretFolderRecord, CliSecretRecord, ICliSecretStore } from '@qodalis/cli-server-abstractions';
import { CliSecrets } from './src/secrets/cli-secrets';
import { loadSecretKeys } from './src/secrets/secret-key';
import { JsonFileSecretStore } from './src/secrets/secret-stores';
import { SecretUsageStore } from './src/secrets/secret-usage';
import { sealExportFile } from './src/secrets/secret-transfer';
import { CliConnections } from './src/connections/cli-connections';
import { JsonFileConnectionStore } from './src/connections/connection-stores';

const out = path.resolve(process.argv[2] ?? 'node-written');
const KEY_HEX = Buffer.alloc(32, 7).toString('hex');
const PASSPHRASE = 'demo-passphrase-123';
const NOW = Date.parse('2026-12-29T10:00:00.000Z');
const logger = { debug() {}, info() {}, warn() {}, error() {} };
const keys = () => loadSecretKeys({ env: { QCLI_SECRETS_KEY: KEY_HEX }, dataDir: out, allowGenerated: false });
const ADMIN = { kind: 'person' as const, admin: true };

fs.rmSync(out, { recursive: true, force: true });
fs.mkdirSync(out, { recursive: true });
const sub = (name: string): string => {
    const dir = path.join(out, name);
    fs.mkdirSync(dir, { recursive: true });
    return dir;
};

/** A store that works like the file store until it has done `dieAfter` writes, then every write throws, as when the process is gone. */
class Dying implements ICliSecretStore {
    readonly shared = false;
    writes = 0;
    constructor(private readonly inner: JsonFileSecretStore, private readonly dieAfter: number) {}
    private write(): void {
        if (++this.writes > this.dieAfter) throw new Error('process died');
    }
    list() { return this.inner.list(); }
    get(k: string) { return this.inner.get(k); }
    async put(r: CliSecretRecord, v?: number) { this.write(); return this.inner.put(r, v as never); }
    async delete(k: string) { this.write(); return this.inner.delete(k); }
    listFolders() { return this.inner.listFolders(); }
    async putFolder(f: CliSecretFolderRecord) { this.write(); return this.inner.putFolder(f); }
    async deleteFolder(p: string) { this.write(); return this.inner.deleteFolder(p); }
}

async function main(): Promise<void> {
    const manifest: Record<string, unknown> = { node: '4f93a08e', masterKeyHex: KEY_HEX, passphrase: PASSPHRASE };

    // 1. A secrets store: a text secret, a login secret with two versions, an environment record, a folder with rules
    {
        const dir = sub('store');
        const secrets = new CliSecrets({ store: new JsonFileSecretStore(path.join(dir, 'secrets.json')), keys: keys(), logger, now: () => NOW });
        await secrets.start();
        await secrets.set('demo/api-key', 'api-demo-1', { description: 'The demo API key' } as never);
        await secrets.put('demo/db', { type: 'login', fields: { username: 'app-demo', password: 'pw-demo-1' }, description: 'The demo database', by: 'demo' } as never);
        await secrets.put('demo/db', { fields: { password: 'pw-demo-2' }, by: 'demo' } as never);
        await secrets.put('demo/db@prod', { fields: { username: 'app-prod', password: 'pw-prod-1' }, by: 'demo' } as never);
        await secrets.putFolder('demo', { description: 'The demo folder', rules: [{ subject: { kind: 'group', id: 'readers' }, actions: ['read'] }], inherit: true });
        const items = (await secrets.list({})).items;
        manifest.store = {
            names: items.map((i) => i.name).sort(),
            apiKey: secrets.getSync('demo/api-key'),
            dbUsername: secrets.getSync('demo/db', 'username'),
            dbPassword: secrets.getSync('demo/db', 'password'),
            dbVersion: (await secrets.describe('demo/db'))!.version,
            dbPasswordV1: await secrets.revealVersion('demo/db', 1, 'password'),
            dbPasswordV2: await secrets.revealVersion('demo/db', 2, 'password'),
            dbProdVersion: (await secrets.describe('demo/db@prod'))!.version,
            dbProdPassword: await secrets.revealVersion('demo/db@prod', 1, 'password'),
            folderRules: secrets.folderRecords().find((f) => f.path === 'demo')?.rules,
        };
        // 2. An export file (with the history) and its passphrase
        const exported = secrets.forCaller(ADMIN as never).exportItems({ history: true });
        const file = await sealExportFile(JSON.stringify({ format: 1, exportedAt: '2026-12-29T10:00:00.000Z', items: exported.items }), PASSPHRASE);
        fs.mkdirSync(sub('export'), { recursive: true });
        fs.writeFileSync(path.join(out, 'export', 'secrets-export.qcli'), file);
        manifest.export = { names: exported.items.map((i) => `${i.name}${i.environment ? `@${i.environment}` : ''}`).sort(), count: exported.items.length };
        secrets.stop();
    }

    // 3. The journal of a folder rename that stopped in the phase `writing`, and one in the phase `deleting`
    for (const [name, dieAfter] of [['journal-writing', 3], ['journal-deleting', 5]] as const) {
        const dir = sub(name);
        const file = path.join(dir, 'secrets.json');
        const seed = new CliSecrets({ store: new JsonFileSecretStore(file), keys: keys(), logger, now: () => NOW, instanceId: 'node-a' });
        await seed.start();
        await seed.set('old/a', 'value-of-a-demo-1');
        await seed.set('old/b', 'value-of-b-demo-1');
        await seed.putFolder('old', { description: 'the old folder' });
        seed.stop();
        const dying = new CliSecrets({ store: new Dying(new JsonFileSecretStore(file), dieAfter), keys: keys(), logger, now: () => NOW, instanceId: 'node-a' });
        await dying.start();
        // a rename cut in the phase `writing` fails; one cut after the journal says `deleting` completes in memory (Node logs the removals it could not do)
        await dying.renameFolder('old', 'new').catch(() => undefined);
        dying.stop();
        const raw = JSON.parse(fs.readFileSync(file, 'utf8')) as { items: Array<{ name: string }>; folders: Array<{ path: string; description?: string }> };
        manifest[name] = {
            phase: JSON.parse(raw.folders.find((f) => f.path === '$rename-journal')!.description!).phase,
            names: raw.items.map((i) => i.name).sort(),
            folders: raw.folders.map((f) => f.path).sort(),
        };
        // what Node itself ends as when it starts on that file
        const copy = path.join(out, `${name}-recovered-by-node.json`);
        fs.copyFileSync(file, copy);
        const recovered = new CliSecrets({ store: new JsonFileSecretStore(copy), keys: keys(), logger, now: () => NOW, instanceId: 'node-b' });
        await recovered.start();
        (manifest[name] as Record<string, unknown>).recovered = {
            names: (await recovered.list({})).items.map((i) => i.name).sort(),
            folders: recovered.folderRecords().map((f) => f.path).sort(),
            valueOfFirst: recovered.getSync((await recovered.list({})).items.map((i) => i.name).sort()[0]),
        };
        recovered.stop();
        fs.rmSync(copy);
    }

    // 4. A connections file with a stored connection and its managed secret (the password)
    {
        const dir = sub('connections');
        const secrets = new CliSecrets({ store: new JsonFileSecretStore(path.join(dir, 'secrets.json')), keys: keys(), logger, now: () => NOW });
        await secrets.start();
        const connections = new CliConnections({ store: new JsonFileConnectionStore(path.join(dir, 'connections.json')), secrets, logger, dataDir: dir } as never);
        await connections.start();
        await connections.create({
            name: 'main-db', type: 'postgres', description: 'The demo database',
            settings: { host: 'db.demo.local', port: 5432, database: 'app', username: 'app_user', password: 'pw-demo-conn-1' },
        } as never);
        const resolved = connections.resolve('main-db')!;
        manifest.connections = {
            name: 'main-db', type: resolved.type, kind: resolved.kind, connectionString: resolved.connectionString, settings: resolved.settings,
            managedSecret: { name: 'connection:main-db:password', managed: (await secrets.describe('connection:main-db:password'))?.managed, value: secrets.getSync('connection:main-db:password') },
        };
        connections.stop();
        secrets.stop();
    }

    // 5. The counters of the use of secrets
    {
        const usage = new SecretUsageStore({ file: path.join(out, 'secrets-usage.json'), now: () => NOW });
        usage.load();
        usage.record('demo/api-key', 'flow:nightly');
        usage.record('demo/api-key', 'flow:nightly');
        usage.record('demo/api-key', 'setting:weather/api/apiKey');
        usage.record('demo/db', 'connection:main-db');
        usage.stop();
        manifest.usage = { 'demo/api-key': usage.consumers('demo/api-key').map((r) => [r.consumer, r.count]), 'demo/db': usage.consumers('demo/db').map((r) => [r.consumer, r.count]) };
    }

    fs.writeFileSync(path.join(out, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);
    process.exit(0);
}

main().catch((err) => {
    console.error(err);
    process.exit(1);
});
