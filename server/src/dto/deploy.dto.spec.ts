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
  it("accepts an allowed database field set", async () => {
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
    [{ SECRET_TOKEN: "secret" }, "non-whitelisted variable"],
    [{ DB_PASSWORD: 123 }, "non-string value"],
    [{ DATABASE_URL: "postgresql://db/customer\0secret" }, "NUL value"],
  ])("rejects %s (%s)", async (runtimeEnv, _reason) => {
    const errors = await validateRequest({ ...baseRequest, runtimeEnv });

    expect(errors).not.toHaveLength(0);
  });

  it("rejects a partial database field set", async () => {
    const errors = await validateRequest({
      ...baseRequest,
      runtimeEnv: {
        DB_HOST: "db.internal",
        DB_PORT: "5432",
        DB_NAME: "customer",
        DB_USER: "customer",
      },
    });

    expect(errors).not.toHaveLength(0);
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
