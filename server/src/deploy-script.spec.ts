import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "fs";
import { spawnSync } from "child_process";
import { tmpdir } from "os";
import { join } from "path";

describe("deploy.sh", () => {
  const script = readFileSync(
    join(__dirname, "../../deploy/deploy.sh"),
    "utf8",
  );
  const scriptPath = join(__dirname, "../../deploy/deploy.sh");

  function runDeployScript(failKubectlMatch?: string) {
    const root = mkdtempSync(join(tmpdir(), "deploy-script-"));
    const binDir = join(root, "bin");
    const kubeconfigDir = join(root, "kubeconfig");
    const kubectlLog = join(root, "kubectl.log");
    mkdirSync(binDir);
    mkdirSync(kubeconfigDir);
    writeFileSync(join(kubeconfigDir, "saas.prod.yml"), "apiVersion: v1\n");
    const fakeKubectl = join(binDir, "kubectl");
    writeFileSync(
      fakeKubectl,
      `#!/bin/bash
printf '%s\\n' "$*" >> "$KUBECTL_LOG"
if [[ "$*" == *"get deployment/"* ]]; then
  printf '%s' "\${PREVIOUS_RUNTIME_ENV_KEYS:-}"
  exit 0
fi
if [[ "$*" == *"create secret generic"* ]]; then
  printf 'apiVersion: v1\\nkind: Secret\\n'
  exit 0
fi
if [[ "$*" == *"apply -f -"* ]]; then
  cat >/dev/null
fi
if [[ -n "\${FAIL_KUBECTL_MATCH:-}" && "$*" == *"$FAIL_KUBECTL_MATCH"* ]]; then
  exit 9
fi
printf 'ok\\n'
`,
    );
    chmodSync(fakeKubectl, 0o700);

    const result = spawnSync(
      "bash",
      [
        scriptPath,
        "saas",
        "prod",
        "lm-customer",
        "registry.example.com/lm-customer:version",
        "web-cloud",
      ],
      {
        encoding: "utf8",
        env: {
          ...process.env,
          PATH: `${binDir}:${process.env.PATH}`,
          KUBECONFIG_DIR: kubeconfigDir,
          KUBECTL_LOG: kubectlLog,
          PREVIOUS_RUNTIME_ENV_KEYS: "DB_OLD,DB_PASSWORD",
          FAIL_KUBECTL_MATCH: failKubectlMatch ?? "",
          RUNTIME_ENV_KEYS: "DATABASE_URL,DB_PASSWORD",
          DATABASE_URL: "database-url-sentinel",
          DB_PASSWORD: "database-password-sentinel",
        },
      },
    );
    const commands = existsSync(kubectlLog)
      ? readFileSync(kubectlLog, "utf8")
      : "";
    rmSync(root, { recursive: true, force: true });
    return { result, commands };
  }

  it("uses kubectl wildcard image update for the target deployment", () => {
    expect(script).toContain('"*=$IMAGE_VERSION"');
    expect(script).not.toContain('"$DEPLOY_KEY"="$IMAGE_VERSION"');
  });

  it("creates and applies the runtime Secret before setting env and image", () => {
    const createSecret = script.indexOf("create secret generic");
    const applySecret = script.indexOf("apply -f -");
    const setEnv = script.indexOf("set env deployment/");
    const setImage = script.indexOf("set image deployment/");

    expect(createSecret).toBeGreaterThan(-1);
    expect(applySecret).toBeGreaterThan(createSecret);
    expect(setEnv).toBeGreaterThan(applySecret);
    expect(setImage).toBeGreaterThan(setEnv);
    expect(script).toContain("set -euo pipefail");
  });

  it("uses private temporary files and a pod-template checksum", () => {
    expect(script).toContain("umask 077");
    expect(script).toContain("mktemp -d");
    expect(script).toContain("trap");
    expect(script).toContain("linkmore.com/runtime-env-checksum");
    expect(script).toContain("linkmore.com/runtime-env-keys");
  });

  it("does not enable command tracing or echo indirect runtime values", () => {
    expect(script).not.toMatch(/set\s+-[^\n]*x/);
    expect(script).not.toMatch(/echo[^\n]*\$\{!/);
  });

  it("reconciles removed managed keys without printing runtime values", () => {
    const { result, commands } = runDeployScript();

    expect(result.status).toBe(0);
    expect(commands).toContain("set env deployment/lm-customer");
    expect(commands).toContain("DB_OLD-");
    expect(commands).toContain("--from=secret/lm-customer-runtime-env");
    expect(commands).toContain("set image deployment/lm-customer");
    expect(`${result.stdout}${result.stderr}`).not.toContain(
      "database-url-sentinel",
    );
    expect(`${result.stdout}${result.stderr}`).not.toContain(
      "database-password-sentinel",
    );
  });

  it.each(["apply -f -", "--from=secret/", "patch deployment/"])(
    "does not update the image when a runtime step fails: %s",
    (failedCommand) => {
      const { result, commands } = runDeployScript(failedCommand);

      expect(result.status).not.toBe(0);
      expect(commands).toContain(failedCommand);
      expect(commands).not.toContain("set image deployment/");
    },
  );
});
