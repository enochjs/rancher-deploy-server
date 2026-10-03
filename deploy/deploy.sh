#!/bin/bash
set -euo pipefail

# 传入参数
PLATFORM=${1:-}          # xinhee / shanshan
DEPLOY_ENV=${2:-}        # test / prod
DEPLOY_KEY=${3:-}        # deployment 名称
IMAGE_VERSION=${4:-}     # 镜像 tag 比如 registry/app:v1
DEPLOY_NAMESPACE=${5:-}  # 默认 web-cloud-test

if [ -z "$PLATFORM" ] || [ -z "$DEPLOY_ENV" ] || [ -z "$DEPLOY_KEY" ] || [ -z "$IMAGE_VERSION" ]; then
  echo "参数不足，需要：PLATFORM DEPLOY_ENV DEPLOY_KEY IMAGE_VERSION"
  exit 1
fi

# 如何deploy_env = main prod pre 则 使用 prod 对应的 kubeconfig
if [ "$DEPLOY_ENV" = "main" ] || [ "$DEPLOY_ENV" = "prod" ]; then
  DEPLOY_ENV="prod"
fi

# 如何deploy_env = test stage dev  则 使用 test 对应的 kubeconfig
if [ "$DEPLOY_ENV" = "test" ] || [ "$DEPLOY_ENV" = "stage" ]; then
  DEPLOY_ENV="test"
fi

# 如果 DEPLOY_NAMESPACE 没传，
if [ -z "$DEPLOY_NAMESPACE" ]; then
  if [ "$DEPLOY_ENV" = "prod" ]; then
    DEPLOY_NAMESPACE="web-cloud"
  elif [ "$DEPLOY_ENV" = "pre" ]; then
    DEPLOY_NAMESPACE="web-cloud-pre"
  elif [ "$DEPLOY_ENV" = "test" ]; then
    DEPLOY_NAMESPACE="web-cloud-test"
  elif [ "$DEPLOY_ENV" = "dev" ]; then
    DEPLOY_NAMESPACE="web-cloud-dev"
  fi
fi

# 动态选 kubeconfig
KUBECONFIG_DIR=${KUBECONFIG_DIR:-/kubeconfig}
KCFG="${KUBECONFIG_DIR}/${PLATFORM}.${DEPLOY_ENV}.yml"

if [ ! -f "$KCFG" ]; then
  echo "kubeconfig 不存在: $KCFG"
  exit 1
fi

export KUBECONFIG="$KCFG"

echo "使用 kubeconfig：$KCFG"
echo "部署：deployment/$DEPLOY_KEY"
echo "镜像：$IMAGE_VERSION"
echo "部署 namespace：$DEPLOY_NAMESPACE"

if [ -n "${RUNTIME_ENV_KEYS:-}" ]; then
  umask 077
  RUNTIME_ENV_DIR=$(mktemp -d)
  trap 'rm -rf "$RUNTIME_ENV_DIR"' EXIT
  RUNTIME_SECRET_NAME="${DEPLOY_KEY}-runtime-env"
  IFS=',' read -r -a RUNTIME_KEYS <<< "$RUNTIME_ENV_KEYS"
  SECRET_FILE_ARGS=()

  for RUNTIME_INDEX in "${!RUNTIME_KEYS[@]}"; do
    RUNTIME_KEY="${RUNTIME_KEYS[$RUNTIME_INDEX]}"
    RUNTIME_VALUE_KEY="LINKMORE_RUNTIME_ENV_${RUNTIME_INDEX}"
    if [[ ! "$RUNTIME_KEY" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
      echo "运行时环境变量名不合法"
      exit 1
    fi
    if [ -z "${!RUNTIME_VALUE_KEY+x}" ]; then
      echo "运行时环境变量缺失"
      exit 1
    fi

    RUNTIME_FILE="$RUNTIME_ENV_DIR/$RUNTIME_KEY"
    printf '%s' "${!RUNTIME_VALUE_KEY}" > "$RUNTIME_FILE"
    SECRET_FILE_ARGS+=("--from-file=${RUNTIME_KEY}=${RUNTIME_FILE}")
  done

  kubectl -n "$DEPLOY_NAMESPACE" create secret generic "$RUNTIME_SECRET_NAME" \
    "${SECRET_FILE_ARGS[@]}" \
    --dry-run=client -o yaml |
    kubectl -n "$DEPLOY_NAMESPACE" apply -f -

  PREVIOUS_RUNTIME_ENV_KEYS=$(kubectl -n "$DEPLOY_NAMESPACE" get deployment/"$DEPLOY_KEY" \
    -o jsonpath='{.spec.template.metadata.annotations.linkmore\.com/runtime-env-keys}')
  REMOVE_ENV_ARGS=()
  if [ -n "$PREVIOUS_RUNTIME_ENV_KEYS" ]; then
    IFS=',' read -r -a PREVIOUS_RUNTIME_KEYS <<< "$PREVIOUS_RUNTIME_ENV_KEYS"
    for PREVIOUS_RUNTIME_KEY in "${PREVIOUS_RUNTIME_KEYS[@]}"; do
      if [[ ! "$PREVIOUS_RUNTIME_KEY" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
        continue
      fi
      case ",$RUNTIME_ENV_KEYS," in
        *",$PREVIOUS_RUNTIME_KEY,"*) ;;
        *) REMOVE_ENV_ARGS+=("${PREVIOUS_RUNTIME_KEY}-") ;;
      esac
    done
  fi

  if [ "${#REMOVE_ENV_ARGS[@]}" -gt 0 ]; then
    kubectl -n "$DEPLOY_NAMESPACE" set env deployment/"$DEPLOY_KEY" \
      --containers='*' \
      "${REMOVE_ENV_ARGS[@]}"
  fi

  # 显式指定名称，避免 kubectl --from=secret 将小写变量转成大写。
  RUNTIME_CONTAINER_NAMES=$(kubectl -n "$DEPLOY_NAMESPACE" get deployment/"$DEPLOY_KEY" \
    -o jsonpath='{.spec.template.spec.containers[*].name}')
  if [ -z "$RUNTIME_CONTAINER_NAMES" ]; then
    echo "部署没有可注入环境变量的容器"
    exit 1
  fi
  RUNTIME_PATCH_FILE="$RUNTIME_ENV_DIR/env-patch.json"
  {
    printf '{"spec":{"template":{"spec":{"containers":['
    CONTAINER_SEPARATOR=""
    for RUNTIME_CONTAINER_NAME in $RUNTIME_CONTAINER_NAMES; do
      printf '%s{"name":"%s","env":[' "$CONTAINER_SEPARATOR" "$RUNTIME_CONTAINER_NAME"
      ENV_SEPARATOR=""
      for RUNTIME_KEY in "${RUNTIME_KEYS[@]}"; do
        printf '%s{"name":"%s","value":null,"valueFrom":{"configMapKeyRef":null,"fieldRef":null,"resourceFieldRef":null,"secretKeyRef":{"name":"%s","key":"%s","optional":false}}}' \
          "$ENV_SEPARATOR" "$RUNTIME_KEY" "$RUNTIME_SECRET_NAME" "$RUNTIME_KEY"
        ENV_SEPARATOR=","
      done
      printf ']}'
      CONTAINER_SEPARATOR=","
    done
    printf ']}}}}'
  } > "$RUNTIME_PATCH_FILE"
  kubectl -n "$DEPLOY_NAMESPACE" patch deployment/"$DEPLOY_KEY" \
    --type=strategic --patch-file="$RUNTIME_PATCH_FILE"

  RUNTIME_CHECKSUM=$(
    for RUNTIME_KEY in "${RUNTIME_KEYS[@]}"; do
      printf '%s\0' "$RUNTIME_KEY"
      cat "$RUNTIME_ENV_DIR/$RUNTIME_KEY"
      printf '\0'
    done | sha256sum | awk '{print $1}'
  )

  kubectl -n "$DEPLOY_NAMESPACE" patch deployment/"$DEPLOY_KEY" \
    --type=merge \
    -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"linkmore.com/runtime-env-checksum\":\"$RUNTIME_CHECKSUM\",\"linkmore.com/runtime-env-keys\":\"$RUNTIME_ENV_KEYS\"}}}}}"
fi

# 更新镜像；前面的 Secret、环境变量或 checksum 更新失败时不会执行到这里。
kubectl -n "$DEPLOY_NAMESPACE" set image deployment/"$DEPLOY_KEY" \
  "*=$IMAGE_VERSION" --record

# 查看 rollout 过程
kubectl -n "$DEPLOY_NAMESPACE" rollout status deployment/"$DEPLOY_KEY"
