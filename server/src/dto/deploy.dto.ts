import {
  IsString,
  IsNotEmpty,
  IsOptional,
  IsObject,
  Validate,
  ValidateIf,
  ValidationArguments,
  ValidatorConstraint,
  ValidatorConstraintInterface,
} from "class-validator";

export const MAX_RUNTIME_ENV_VARIABLES = 32;
export const MAX_RUNTIME_ENV_KEY_LENGTH = 64;
export const MAX_RUNTIME_ENV_VALUE_LENGTH = 8192;
export const RUNTIME_ENV_NAME_PATTERN = /^[A-Z_][A-Z0-9_]*$/;

const REQUIRED_DATABASE_KEYS = [
  "DB_HOST",
  "DB_PORT",
  "DB_NAME",
  "DB_USER",
  "DB_PASSWORD",
];

export function isAllowedRuntimeEnvKey(key: string): boolean {
  return (
    key === "DATABASE_URL" ||
    key === "APP_ENV" ||
    key === "NODE_ENV" ||
    /^DB_[A-Z0-9_]+$/.test(key)
  );
}

@ValidatorConstraint({ name: "runtimeEnv", async: false })
class RuntimeEnvConstraint implements ValidatorConstraintInterface {
  validate(value: unknown): boolean {
    if (typeof value !== "object" || value === null || Array.isArray(value)) {
      return false;
    }

    const runtimeEnv = value as Record<string, unknown>;
    const keys = Object.keys(runtimeEnv);
    if (keys.length === 0 || keys.length > MAX_RUNTIME_ENV_VARIABLES) {
      return false;
    }

    for (const key of keys) {
      const runtimeValue = runtimeEnv[key];
      if (
        key.length === 0 ||
        key.length > MAX_RUNTIME_ENV_KEY_LENGTH ||
        !RUNTIME_ENV_NAME_PATTERN.test(key) ||
        !isAllowedRuntimeEnvKey(key) ||
        typeof runtimeValue !== "string" ||
        runtimeValue.length > MAX_RUNTIME_ENV_VALUE_LENGTH ||
        runtimeValue.includes("\0")
      ) {
        return false;
      }
    }

    return (
      Object.prototype.hasOwnProperty.call(runtimeEnv, "DATABASE_URL") ||
      REQUIRED_DATABASE_KEYS.every((key) =>
        Object.prototype.hasOwnProperty.call(runtimeEnv, key),
      )
    );
  }

  defaultMessage(_args: ValidationArguments): string {
    return "runtimeEnv contains invalid or incomplete runtime variables";
  }
}

export class DeployDto {
  @IsString()
  @IsNotEmpty()
  platform: string;

  @IsString()
  @IsNotEmpty()
  env: string;

  @IsString()
  @IsNotEmpty()
  key: string;

  @IsString()
  @IsNotEmpty()
  image: string;

  @IsString()
  @IsOptional()
  namespace?: string;

  @ValidateIf((_object, value) => value !== undefined)
  @IsObject()
  @Validate(RuntimeEnvConstraint)
  runtimeEnv?: Record<string, string>;
}
