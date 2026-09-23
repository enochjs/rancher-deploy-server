import { AppController } from "./app.controller";
import { GUARDS_METADATA } from "@nestjs/common/constants";

describe("AppController deploy logging", () => {
  const password = "controller-password-sentinel";

  afterEach(() => {
    jest.restoreAllMocks();
  });

  it("does not require an authentication guard for deploy", () => {
    expect(
      Reflect.getMetadata(GUARDS_METADATA, AppController.prototype.deploy),
    ).toBeUndefined();
  });

  it("logs runtime keys without logging values", async () => {
    const dockerService = {
      deployVpn: jest.fn().mockResolvedValue({ success: true, output: "ok" }),
    };
    const controller = new AppController(dockerService as any);
    const log = jest.spyOn(console, "log").mockImplementation(() => undefined);

    await controller.deploy({
      platform: "vpn_saas",
      env: "prod",
      key: "lm-customer",
      image: "registry.example.com/lm-customer:version",
      namespace: "web-cloud",
      runtimeEnv: { DB_PASSWORD: password },
    });

    const logged = JSON.stringify(log.mock.calls);
    expect(logged).toContain("DB_PASSWORD");
    expect(logged).not.toContain(password);
    expect(dockerService.deployVpn).toHaveBeenCalledWith(
      "vpn_saas",
      "prod",
      "lm-customer",
      "registry.example.com/lm-customer:version",
      "web-cloud",
      { DB_PASSWORD: password },
    );
  });

  it("returns a generic deployment error even if the service error is sensitive", async () => {
    const dockerService = {
      deployVpn: jest.fn().mockResolvedValue({
        success: false,
        error: `deploy failed: ${password}`,
      }),
    };
    const controller = new AppController(dockerService as any);
    jest.spyOn(console, "log").mockImplementation(() => undefined);
    jest.spyOn(console, "error").mockImplementation(() => undefined);

    try {
      await controller.deploy({
        platform: "vpn_saas",
        env: "prod",
        key: "lm-customer",
        image: "registry.example.com/lm-customer:version",
        runtimeEnv: { DB_PASSWORD: password },
      });
      throw new Error("expected deploy to fail");
    } catch (error: any) {
      expect(error.getResponse()).toEqual({
        success: false,
        error: "deploy failed",
      });
      expect(JSON.stringify(error.getResponse())).not.toContain(password);
    }
  });
});
