
### 按站点和环境更新 Rancher token

在运维工作站的本仓库运行以下命令。第一条检查杉杉测试环境的配置、VPN 路由和 Rancher HTTPS 连接；第二条登录同一站点并更新发布凭据。

```sh
python3 -B scripts/rotate_rancher_token.py shanshan test --check
python3 -B scripts/rotate_rancher_token.py shanshan test
```

命令使用已有 SSH 别名 `linkmore-server`，打包机仓库为 `/home/linkmore/workspace/rancher-deploy-server`。默认凭据文件为 `~/enochjs/ai/codex-skills/lm-devops-skill/.env`，可通过 `--env-file` 指定。各站点按 `<站点>_RANCHER_<环境>_URL`、`_USERNAME`、`_PASSWORD` 配置，键名使用大写；URL 为 Rancher 的 HTTPS 根地址。账号、密码只在实际轮换时通过 SSH 标准输入传给打包机。

| 已配置目标 | 可用环境 | 发布网络 |
| --- | --- | --- |
| `bettas` | `test`、`prod` | 默认容器 |
| `shanshan` | `test`、`prod` | 杉杉 VPN |
| `tangshi` | `prod` | 默认容器 |

`stage` 映射到 `test`，`main` 映射到 `prod`。同站点同环境的服务共用一个 token。`xinhee` 还需配置对应环境的 Rancher 凭据与信任信息。现有 `saas` 环境使用客户端证书。

脚本根据 `configs/config.json` 选择发布容器并核实 kubeconfig 的宿主机挂载。预检只请求 Rancher 的 `/ping`。实际更新时，脚本登录对应 Rancher，为当前集群申请 kubeconfig，用候选 token 读取目标环境的 Deployment，再按当前上下文定位用户，原子替换该用户的 token 值。成功会回读文件。输出 `updated` 表示已更换，`unchanged` 表示 Rancher 返回了同一枚可用 token，`checked` 表示预检通过。

杉杉测试环境的登录地址和发布地址不同。这一对地址单独登记在打包机的 `configs/rancher-aliases.json`。脚本经 VPN 连接部署文件中的地址，用杉杉测试 CA 验证同一张证书同时覆盖两个地址，再通过可达的发布入口登录。其他站点使用严格同源匹配。

已登记站点的公钥指纹位于工作站的 `configs/rancher-pins.json`，各自的公开 CA 位于打包机的 `configs/rancher-ca/`。公钥变化时，脚本走相同发布线路，用该站点登记的 CA 核对新证书的签名、有效期和访问地址，然后用新指纹建立 HTTPS 连接。实际更新成功后自动记住新指纹。若站点连同根 CA 也更换，需要通过可信管理渠道重新登记。VPN 中断、账号失效等故障会报告对应的失败阶段。

### 添加kubeconfig配置
1. 登录rancher 找到对应的project 右上角 copy kubeConfig clipboard
2. 文件命名规范，projectName.env.yml
3. 设置insecure-skip-tls-verify: true;如下

```yml
apiVersion: v1
kind: Config
clusters:
- name: "local"
  cluster:
    server: "https://114.55.130.93:31684/k8s/clusters/local"
    insecure-skip-tls-verify: true
```

### 添加vpn 配置 如果需要vpn的话, 支持多个vpn, 不需要vpn则不用配
1. 添加格式如: config.help.json
  ```
  {
    "name": "vpn_${projectName}",
    "server": "${vpn_server}",
    "user": "${vpn_user}",
    "pass": "${vpn_pass}",
    "ec_ver": "7.6.7"
  }
  ```

### 下载 kubectl-cli 放到 deploy 目录下 命名为kubectl
参考download-kubectl.sh

### 下载 docker-cli 放到server目录下 docker-cli/docker
参考 download-docker-cli.sh

###  安装docker-compose依赖
cd docker-compose
yarn install
sh start.sh

### docker 使用的是主机的docker，所以需要你的主机安装docker


### 测试网络是否正常
curl -X POST http://localhost:9090/ping \
     -H "Content-Type: application/json" \
     -d '{"platform": "vpn_projectName"}'

返回success true则为正常
### 发布
`/deploy` 是内部接口，生产流量应使用 HTTPS；如果暂未启用 HTTPS，必须确保
9090 端口只经过可信私网且不对公网开放。

```bash
curl -X POST http://localhost:9090/deploy \
  -H "Content-Type: application/json" \
  -d '{
  "platform": "vpn_projectName",
  "env": "test",
  "key": "scm-saas",
  "image": "your_image_name"
}'
```

kubectl -n "$DEPLOY_NAMESPACE" set image deployment/"$DEPLOY_KEY" \
  "*=$IMAGE_VERSION" --record

### 容器内排查 / 测试

> 说明：部署最终是在 cli 容器内执行 `deploy.sh`。
> 有配 vpn 的平台跑在 `vpn_${projectName}` 容器里；没配 vpn 的平台会回退到 `docker-default-cli` 容器。
> deploy.sh 收到的平台参数是去掉 `vpn_` 前缀的名字（如 `vpn_tangshi` -> `tangshi`）。

下面变量按需修改后整段执行即可：

```bash
# ===== 改这里 =====
CLI=docker-default-cli   # 有 vpn 就填 vpn_xxx，没 vpn 填 docker-default-cli
PLATFORM=tangshi         # deploy.sh 用的平台名（不带 vpn_ 前缀）
ENV=prod                 # prod / test
KEY=scm-saas             # deployment 名称
IMAGE=registry.cn-hangzhou.aliyuncs.com/uf-scm/scm-tangshi-web:lm-scm-tangshi-web-2026-05-31-1_1
NS=web-cloud             # namespace，prod 默认 web-cloud / test 默认 web-cloud-test
KCFG=/kubeconfig/${PLATFORM}.${ENV}.yml
# ==================

# 1. 确认 cli 容器在跑
docker ps --format '{{.Names}}'

# 2. 确认 kubeconfig 与 deploy.sh 存在
docker exec $CLI ls -l $KCFG /usr/local/bin/deploy.sh

# 3. 取出集群地址 host:port
SRV=$(docker exec $CLI sh -c "grep server: $KCFG | sed -E 's#.*https?://([^/\"]+).*#\1#'")
HOST=${SRV%%:*}; PORT=${SRV##*:}
echo "集群地址: $HOST:$PORT"

# 4. 网络连通性：ICMP（能 ping）≠ 端口能连，重点看端口
docker exec $CLI sh -c "ping -c 2 -W 2 $HOST" || echo "ping 不通"
docker exec $CLI sh -c "timeout 8 sh -c '</dev/tcp/$HOST/$PORT' && echo '端口可连' || echo '端口不可连(可能需 vpn / 防火墙白名单)'"

# 5. kubectl 只读连通性测试（不会改动线上）
docker exec -e KUBECONFIG=$KCFG $CLI kubectl -n $NS get deploy $KEY

# 6. 手动跑一次完整部署（确认无误后再执行，会真正更新镜像）
docker exec $CLI bash /usr/local/bin/deploy.sh $PLATFORM $ENV $KEY $IMAGE $NS
```
