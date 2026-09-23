import { Injectable } from "@nestjs/common";
import { execFile } from "child_process";
import { readFileSync } from "fs";
import { join } from "path";
import { isAllowedRuntimeEnvKey } from "./dto/deploy.dto";

type CommandOptions = {
  maxBuffer: number;
  timeout?: number;
  env?: NodeJS.ProcessEnv;
};

@Injectable()
export class DockerService {
  protected runFile(
    file: string,
    args: string[],
    options: CommandOptions,
  ): Promise<{ stdout: string; stderr: string }> {
    return new Promise((resolve, reject) => {
      execFile(
        file,
        args,
        { ...options, encoding: "utf8" },
        (error, stdout, stderr) => {
          if (error) {
            reject(Object.assign(error, { stdout, stderr }));
            return;
          }
          resolve({ stdout, stderr });
        },
      );
    });
  }

  /**
   * 获取当前运行的容器列表
   */
  async listContainers(): Promise<string[]> {
    try {
      const { stdout } = await this.runFile(
        "docker",
        ["ps", "--format", "{{.Names}}"],
        { maxBuffer: 1024 * 1024 },
      );
      return stdout
        .split("\n")
        .map((line) => line.trim())
        .filter((line) => line.length > 0);
    } catch (error) {
      return [];
    }
  }

  async getVpn(platform: string): Promise<any> {
    const configPath = join(__dirname, "config.json");
    const config = readFileSync(configPath, "utf8");
    const configData = JSON.parse(config);
    const vpn = configData.vpns.find((v: any) => v.name === platform);
    return vpn;
  }

  /**
   * 执行部署命令
   */
  async deployVpn(
    platform: string,
    deployEnv: string,
    deployKey: string,
    imageVersion: string,
    namespace?: string,
    runtimeEnv?: Record<string, string>,
  ): Promise<{ success: boolean; output?: string; error?: string }> {
    const vpn = await this.getVpn(platform);
    const dockerName = vpn ? platform : "docker-default-cli";

    const platformName = platform.replace("vpn_", "");
    const runtimeKeys = Object.keys(runtimeEnv ?? {}).sort();
    if (runtimeKeys.some((key) => !isAllowedRuntimeEnvKey(key))) {
      return { success: false, error: "deploy failed" };
    }

    const args = ["exec"];
    if (runtimeKeys.length > 0) {
      args.push("-e", "RUNTIME_ENV_KEYS");
      for (const key of runtimeKeys) {
        args.push("-e", key);
      }
    }
    args.push(
      dockerName,
      "bash",
      "/usr/local/bin/deploy.sh",
      platformName,
      deployEnv,
      deployKey,
      imageVersion,
      namespace ?? "",
    );

    const childEnv =
      runtimeKeys.length > 0
        ? {
            ...process.env,
            RUNTIME_ENV_KEYS: runtimeKeys.join(","),
            ...runtimeEnv,
          }
        : undefined;

    try {
      const { stdout } = await this.runFile("docker", args, {
        maxBuffer: 10 * 1024 * 1024, // 10MB
        timeout: 1200000, // 20 minutes
        env: childEnv,
      });
      return {
        success: true,
        output: stdout,
      };
    } catch (error: any) {
      const diagnostic = [error?.stdout, error?.stderr, error?.message]
        .filter((value) => typeof value === "string")
        .join(" ");
      if (/not running|no such container/i.test(diagnostic)) {
        return {
          success: false,
          error: `container ${dockerName} not running`,
        };
      }
      return {
        success: false,
        error: "deploy failed",
      };
    }
  }

  /**
   * Ping VPN 容器
   */
  async pingVpn(platform: string): Promise<{
    success: boolean;
    server?: string;
    error?: string;
  }> {
    const containers = await this.listContainers();
    if (!containers.includes(platform)) {
      return {
        success: false,
        error: `container ${platform} not running`,
      };
    }

    try {
      // 根据 platform 从config.json 中读取server
      const vpn = await this.getVpn(platform);
      if (!vpn) {
        return {
          success: false,
          error: `vpn ${platform} not found`,
        };
      }

      const vpnServer = vpn.server;
      const vpnHost = vpnServer.split(":")[0];
      // 在容器内部 ping VPN 地址
      try {
        await this.runFile(
          "docker",
          ["exec", platform, "ping", "-c", "2", "-W", "2", vpnHost],
          { maxBuffer: 1024 * 1024 },
        );
        return {
          success: true,
          server: vpnServer,
        };
      } catch (pingError) {
        return {
          success: false,
          server: vpnServer,
        };
      }
    } catch (error: any) {
      return {
        success: false,
        error: error.message || String(error),
      };
    }
  }
}
