import "reflect-metadata";
import { DeployValidationPipe } from "../deploy-validation.pipe";
import { plainToInstance } from "class-transformer";
import { validate } from "class-validator";
import { DeployDto } from "./deploy.dto";

const baseRequest = {
  platform: "vpn_saas",
  env: "prod",
  key: "lm-customer",
  image: "registry.example.com/lm-customer:version",
  namespace: "web-cloud",
};

async function validateRequest(input: Record<string, unknown>) {
  return validate(plainToInstance(DeployDto, input));
}

describe("DeployDto runtimeEnv", () => {
  it("accepts a database field set", async () => {
    const errors = await validateRequest({
      ...baseRequest,
      runtimeEnv: {
        APP_ENV: "prod",
        NODE_ENV: "production",
        DB_HOST: "db.internal",
        DB_PORT: "5432",
        DB_NAME: "customer",
        DB_USER: "customer",
        DB_PASSWORD: "test-password-sentinel",
        DB_POOL_SIZE: "20",
        DB_AUTO_SYNC: "false",
      },
    });

    expect(errors).toHaveLength(0);
  });

  it("accepts DATABASE_URL instead of individual database fields", async () => {
    const errors = await validateRequest({
      ...baseRequest,
      runtimeEnv: {
        DATABASE_URL: "postgresql://user:password@db/customer",
      },
    });

    expect(errors).toHaveLength(0);
  });

  it.each([
    [{ "DB-PASSWORD": "secret" }, "invalid variable name"],
    [{ "": "secret" }, "empty variable name"],
    [{ "1TOKEN": "secret" }, "leading digit"],
    [{ "TOKEN\n": "secret" }, "trailing newline"],
    [{ ["X".repeat(65)]: "secret" }, "overlong variable name"],
    [[], "array"],
    [null, "null"],
    [{}, "empty runtime environment"],
    [{ DB_PASSWORD: 123 }, "non-string value"],
    [{ DATABASE_URL: "postgresql://db/customer\0secret" }, "NUL value"],
  ])("rejects %s (%s)", async (runtimeEnv, _reason) => {
    const errors = await validateRequest({ ...baseRequest, runtimeEnv });

    expect(errors).not.toHaveLength(0);
  });

  it("accepts partial database fields without application-specific validation", async () => {
    const errors = await validateRequest({
      ...baseRequest,
      runtimeEnv: {
        DB_HOST: "db.internal",
        DB_PORT: "5432",
        DB_NAME: "customer",
        DB_USER: "customer",
      },
    });

    expect(errors).toHaveLength(0);
  });

  it("accepts application and custom variables without a database", async () => {
    const errors = await validateRequest({
      ...baseRequest,
      runtimeEnv: {
        H5_PUBLIC_ORIGIN: "https://lms.example.com/",
        H5_PC_ORIGIN: "https://gw.example.com/",
        H5_CURSOR_KEYS: '{"current":"key"}',
        custom_token: "custom-secret",
        EMPTY_VALUE: "",
        PATH: "/app/bin",
        RUNTIME_ENV_KEYS: "application-value",
      },
    });
    expect(errors).toHaveLength(0);
  });

  it("preserves environment keys that match object prototype properties", async () => {
    const runtimeEnv = Object.fromEntries([
      ["__proto__", "literal-value"],
      ["constructor", "literal-constructor"],
    ]);
    const dto = await new DeployValidationPipe({
      whitelist: true,
      forbidNonWhitelisted: true,
      transform: true,
    }).transform(
      { ...baseRequest, runtimeEnv },
      { type: "body", metatype: DeployDto },
    );
    expect(Object.keys(dto.runtimeEnv).sort()).toEqual([
      "__proto__",
      "constructor",
    ]);
    expect(await validate(dto)).toHaveLength(0);
  });

  it("rejects more than 32 variables and values longer than 8192 characters", async () => {
    const tooMany = Object.fromEntries(
      Array.from({ length: 33 }, (_, index) => [`DB_VALUE_${index}`, "x"]),
    );
    const [tooManyErrors, tooLongErrors] = await Promise.all([
      validateRequest({ ...baseRequest, runtimeEnv: tooMany }),
      validateRequest({
        ...baseRequest,
        runtimeEnv: { DATABASE_URL: "x".repeat(8193) },
      }),
    ]);

    expect(tooManyErrors).not.toHaveLength(0);
    expect(tooLongErrors).not.toHaveLength(0);
  });

  it("keeps requests without runtimeEnv valid", async () => {
    const errors = await validateRequest(baseRequest);

    expect(errors).toHaveLength(0);
  });
});
