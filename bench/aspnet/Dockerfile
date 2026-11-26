# ASP.NET Core (Kestrel) for bench/compare_fastapi.py --servers ...,kestrel.
# Built and started by the script; to build by hand: docker build -t flpit-stoop-bench-aspnet bench/aspnet
FROM mcr.microsoft.com/dotnet/sdk:10.0 AS build
WORKDIR /src
COPY Bench.csproj .
RUN dotnet restore
COPY Program.cs .
RUN dotnet publish -c Release -o /app --no-restore

FROM mcr.microsoft.com/dotnet/aspnet:10.0
WORKDIR /app
COPY --from=build /app .
ENTRYPOINT ["dotnet", "Bench.dll"]
