import { DeployValidationPipe } from "./deploy-validation.pipe";
import { DeployDto } from "./dto/deploy.dto";

const baseRequest = {
  platform: "saas",
  env: "prod",
  key: "lm-customer",
  image: "registry.example.com/app:version",
};

function createPipe() {
  return new DeployValidationPipe({
    whitelist: true,
    forbidNonWhitelisted: true,
    transform: true,
  });
}

describe("DeployValidationPipe", () => {
  it("accepts a sole literal prototype-named variable from JSON", async () => {
    const runtimeEnv = JSON.parse('{"__proto__":"literal-secret"}');
    const dto = await createPipe().transform(
      { ...baseRequest, runtimeEnv },
      { type: "body", metatype: DeployDto },
    );
    expect(Object.keys(dto.runtimeEnv)).toEqual(["__proto__"]);
    expect(dto.runtimeEnv.__proto__).toBe("literal-secret");
    expect(Object.getPrototypeOf(dto.runtimeEnv)).toBe(Object.prototype);
  });

  it("continues removing object-valued prototype properties", () => {
    const value = JSON.parse(
      '{"nested":{"__proto__":{"polluted":true},"valid":"value"}}',
    );
    createPipe()["stripProtoKeys"](value);
    expect(value).toEqual({ nested: { valid: "value" } });
    expect(Object.getPrototypeOf(value.nested)).toBe(Object.prototype);
    expect(Object.prototype).not.toHaveProperty("polluted");
  });

  it("continues rejecting non-string runtime values at the deployment entry", async () => {
    await expect(
      createPipe().transform(
        { ...baseRequest, runtimeEnv: { CUSTOM_VALUE: { nested: "invalid" } } },
        { type: "body", metatype: DeployDto },
      ),
    ).rejects.toThrow();
  });
});
