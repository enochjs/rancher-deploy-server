import { ValidationPipe } from "@nestjs/common";

export class DeployValidationPipe extends ValidationPipe {
  protected stripProtoKeys(value: unknown): void {
    const descriptor =
      value !== null && typeof value === "object"
        ? Object.getOwnPropertyDescriptor(value, "__proto__")
        : undefined;

    super.stripProtoKeys(value);

    // 字符串形式的同名环境变量不改变对象原型，作为普通自有属性保留。
    if (descriptor && typeof descriptor.value === "string") {
      Object.defineProperty(value, "__proto__", descriptor);
    }
  }
}
