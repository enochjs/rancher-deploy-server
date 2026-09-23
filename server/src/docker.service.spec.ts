import { DockerService } from "./docker.service";

describe("DockerService", () => {
  const password = "password-must-never-enter-argv";

  it("passes runtime values only through the docker child process environment", async () => {
    const service = new DockerService();
    jest.spyOn(service, "getVpn").mockResolvedValue({ name: "vpn_saas" });
    const runFile = jest
      .spyOn(service as any, "runFile")
      .mockResolvedValue({ stdout: "ok", stderr: "" });

    await service.deployVpn(
      "vpn_saas",
      "prod",
      "lm-customer",
      "registry.example.com/lm-customer:version",
      "web-cloud",
      {
        DB_PASSWORD: password,
        DATABASE_URL: "postgresql://user:secret@db/customer",
      },
    );

    const [file, args, rawOptions] = runFile.mock.calls[0];
    const options = rawOptions as { env: Record<string, string> };
    expect(file).toBe("docker");
    expect(args).toEqual(
      expect.arrayContaining([
        "exec",
        "-e",
        "RUNTIME_ENV_KEYS",
        "-e",
        "DATABASE_URL",
        "-e",
        "DB_PASSWORD",
        "vpn_saas",
      ]),
    );
    expect(JSON.stringify(args)).not.toContain(password);
    expect(JSON.stringify(args)).not.toContain("postgresql://");
    expect(options.env.DB_PASSWORD).toBe(password);
    expect(options.env.DATABASE_URL).toBe(
      "postgresql://user:secret@db/customer",
    );
    expect(options.env.RUNTIME_ENV_KEYS).toBe("DATABASE_URL,DB_PASSWORD");
  });

  it("keeps the existing docker invocation when runtimeEnv is absent", async () => {
    const service = new DockerService();
    jest.spyOn(service, "getVpn").mockResolvedValue(undefined);
    const runFile = jest
      .spyOn(service as any, "runFile")
      .mockResolvedValue({ stdout: "ok", stderr: "" });

    await service.deployVpn(
      "vpn_saas",
      "prod",
      "lm-customer",
      "registry.example.com/lm-customer:version",
      "web-cloud",
    );

    const [, args, rawOptions] = runFile.mock.calls[0];
    const options = rawOptions as { env?: Record<string, string> };
    expect(args).toEqual([
      "exec",
      "docker-default-cli",
      "bash",
      "/usr/local/bin/deploy.sh",
      "saas",
      "prod",
      "lm-customer",
      "registry.example.com/lm-customer:version",
      "web-cloud",
    ]);
    expect(options.env).toBeUndefined();
  });

  it("passes runtime values through env for the default CLI container too", async () => {
    const service = new DockerService();
    jest.spyOn(service, "getVpn").mockResolvedValue(undefined);
    const runFile = jest
      .spyOn(service as any, "runFile")
      .mockResolvedValue({ stdout: "ok", stderr: "" });

    await service.deployVpn(
      "vpn_saas",
      "prod",
      "lm-customer",
      "registry.example.com/lm-customer:version",
      "web-cloud",
      { DATABASE_URL: password },
    );

    const [, args, rawOptions] = runFile.mock.calls[0];
    const options = rawOptions as { env: Record<string, string> };
    expect(args).toContain("docker-default-cli");
    expect(JSON.stringify(args)).not.toContain(password);
    expect(options.env.DATABASE_URL).toBe(password);
  });
});
