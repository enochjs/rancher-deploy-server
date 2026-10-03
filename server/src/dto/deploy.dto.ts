import { Transform, Type } from "class-transformer";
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
export const RUNTIME_ENV_NAME_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/;

export function isValidRuntimeEnvKey(key: string): boolean {
  return (
    key.length <= MAX_RUNTIME_ENV_KEY_LENGTH &&
    key === key.trim() &&
    RUNTIME_ENV_NAME_PATTERN.test(key)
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
        !isValidRuntimeEnvKey(key) ||
        typeof runtimeValue !== "string" ||
        runtimeValue.length > MAX_RUNTIME_ENV_VALUE_LENGTH ||
        runtimeValue.includes("\0")
      ) {
        return false;
      }
    }

    return true;
  }

  defaultMessage(_args: ValidationArguments): string {
    return "runtimeEnv contains invalid runtime variables";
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

  // 环境变量按原始键值映射处理，避免 constructor 等名字被 DTO 转换器吞掉。
  @Type(() => Object)
  @Transform(({ obj }) => obj.runtimeEnv, { toClassOnly: true })
  @ValidateIf((_object, value) => value !== undefined)
  @IsObject()
  @Validate(RuntimeEnvConstraint)
  runtimeEnv?: Record<string, string>;
}
