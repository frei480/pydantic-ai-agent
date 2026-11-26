FROM node:26-alpine AS build

# npm-реестр для установки зависимостей: по умолчанию публичный, в ЛВС без интернета —
# локальное зеркало (NPM_REGISTRY в .env). Ссылки из package-lock.json на
# registry.npmjs.org npm переписывает на адрес реестра (replace-registry-host=npmjs).
ARG NPM_REGISTRY=https://registry.npmjs.org/

WORKDIR /app
COPY package*.json ./
# Без аудита: в офлайне база уязвимостей недоступна, запрос к зеркалу лишний
RUN npm ci --registry="${NPM_REGISTRY}" --no-audit --no-fund
COPY . .
RUN npm run build

FROM nginx:stable-alpine

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html

EXPOSE 80
