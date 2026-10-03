import { NestFactory } from "@nestjs/core";
import { DeployValidationPipe } from "./deploy-validation.pipe";
import { AppModule } from "./app.module";

async function bootstrap() {
  const app = await NestFactory.create(AppModule);

  // 启用全局验证管道
  app.useGlobalPipes(
    new DeployValidationPipe({
      whitelist: true,
      forbidNonWhitelisted: true,
      transform: true,
    }),
  );

  console.log("Server is running on port 9090");

  await app.listen(9090, "0.0.0.0");
}
bootstrap();
