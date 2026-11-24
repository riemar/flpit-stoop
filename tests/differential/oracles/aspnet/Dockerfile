# The ASP.NET Core oracle (the gold standard) in a container, so no local .NET SDK is needed.
#   docker build -t stoop-diff-aspnet:net10.0 --build-arg DOTNET_VERSION=10.0 tests/differential/oracles/aspnet
#   docker run --rm -p 127.0.0.1:5099:8080 stoop-diff-aspnet:net10.0
# DOTNET_VERSION picks both the image tags and the target framework (10.0 or newer).
ARG DOTNET_VERSION=10.0

FROM mcr.microsoft.com/dotnet/sdk:${DOTNET_VERSION} AS build
ARG DOTNET_VERSION
WORKDIR /src
COPY Web/Web.csproj Web/
RUN dotnet restore Web/Web.csproj -p:TargetFramework=net${DOTNET_VERSION}
COPY Web/ Web/
RUN dotnet publish Web/Web.csproj -c Release -o /app --no-restore -p:TargetFramework=net${DOTNET_VERSION}

FROM mcr.microsoft.com/dotnet/aspnet:${DOTNET_VERSION}
WORKDIR /app
COPY --from=build /app .
ENV ASPNETCORE_HTTP_PORTS=8080 \
    DOTNET_NOLOGO=1
EXPOSE 8080
ENTRYPOINT ["dotnet", "Web.dll"]
