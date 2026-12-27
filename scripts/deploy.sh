#!/bin/bash

# Petra AI Deployment Script
# This script handles deployment to various environments

set -e

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# Default values
ENVIRONMENT="development"
SKIP_TESTS=false
SKIP_BUILD=false
BACKUP_DB=true

# Function to print colored output
print_status() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

print_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

print_warning() {
    echo -e "${YELLOW}[WARNING]${NC} $1"
}

print_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# Function to show usage
show_usage() {
    echo "Usage: $0 [OPTIONS]"
    echo ""
    echo "Options:"
    echo "  -e, --environment    Environment to deploy to (development|staging|production)"
    echo "  -s, --skip-tests     Skip running tests"
    echo "  -b, --skip-build     Skip building Docker images"
    echo "  -n, --no-backup      Skip database backup (production only)"
    echo "  -h, --help           Show this help message"
    echo ""
    echo "Examples:"
    echo "  $0 -e production"
    echo "  $0 --environment staging --skip-tests"
    echo "  $0 -e development -s -b"
}

# Parse command line arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        -e|--environment)
            ENVIRONMENT="$2"
            shift 2
            ;;
        -s|--skip-tests)
            SKIP_TESTS=true
            shift
            ;;
        -b|--skip-build)
            SKIP_BUILD=true
            shift
            ;;
        -n|--no-backup)
            BACKUP_DB=false
            shift
            ;;
        -h|--help)
            show_usage
            exit 0
            ;;
        *)
            print_error "Unknown option: $1"
            show_usage
            exit 1
            ;;
    esac
done

# Validate environment
if [[ ! "$ENVIRONMENT" =~ ^(development|staging|production)$ ]]; then
    print_error "Invalid environment: $ENVIRONMENT"
    print_error "Must be one of: development, staging, production"
    exit 1
fi

print_status "Starting deployment to $ENVIRONMENT environment..."

# Check if Docker is running
if ! docker info > /dev/null 2>&1; then
    print_error "Docker is not running. Please start Docker and try again."
    exit 1
fi

# Development runs only the infrastructure in containers (the services run
# from source with `pnpm run dev`); staging and production run the full stack:
# api, agent (services/agent-py), web, caddy, postgres and redis.
if [[ "$ENVIRONMENT" == "development" ]]; then
    COMPOSE_FILE="docker/docker-compose.dev.yml"
else
    COMPOSE_FILE="docker/docker-compose.yml"
fi

# Compose reads docker/.env by itself: it sits beside the compose file.
compose() {
    docker compose -f "$COMPOSE_FILE" "$@"
}

# Check if required files exist
REQUIRED_FILES=("$COMPOSE_FILE")
if [[ "$ENVIRONMENT" != "development" ]]; then
    REQUIRED_FILES+=("docker/.env")
fi

for file in "${REQUIRED_FILES[@]}"; do
    if [[ ! -f "$file" ]]; then
        print_error "Required file not found: $file"
        exit 1
    fi
done

# Function to run tests
run_tests() {
    if [[ "$SKIP_TESTS" == "true" ]]; then
        print_warning "Skipping tests as requested"
        return 0
    fi

    print_status "Running tests..."

    print_status "Running API tests..."
    pnpm --filter @petra/api test

    print_status "Running agent tests (services/agent-py)..."
    (cd services/agent-py && uv run pytest -m "not integration")

    print_status "Running web frontend tests..."
    pnpm --filter @petra/web test

    print_status "Running shared package tests..."
    pnpm --filter @petra/shared test

    print_success "All tests passed!"
}

# Function to build Docker images
build_images() {
    if [[ "$SKIP_BUILD" == "true" ]]; then
        print_warning "Skipping Docker image build as requested"
        return 0
    fi

    # Development runs the services from source, so there is nothing to build.
    if [[ "$ENVIRONMENT" == "development" ]]; then
        return 0
    fi

    print_status "Building Docker images..."

    # Through compose, so these are the images it starts and the web build
    # gets its NEXT_PUBLIC_* arguments. One at a time, to fit a small server.
    for service in api agent web; do
        print_status "Building $service image..."
        compose build "$service"
    done

    print_success "Docker images built successfully!"
}

# Function to backup database (production only)
backup_database() {
    if [[ "$ENVIRONMENT" != "production" ]] || [[ "$BACKUP_DB" == "false" ]]; then
        return 0
    fi

    if [[ -z "$(compose ps -q --status running postgres)" ]]; then
        print_warning "Postgres is not running (first deployment?); no backup taken"
        return 0
    fi

    print_status "Creating database backup..."
    
    BACKUP_DIR="backups/$(date +%Y%m%d_%H%M%S)"
    # User data: readable by the deploying user only.
    (umask 077 && mkdir -p "$BACKUP_DIR")
    
    # Create database backup
    compose exec -T postgres \
        pg_dump -U postgres -d petra_ai > "$BACKUP_DIR/database_backup.sql"
    
    # Compress backup
    gzip "$BACKUP_DIR/database_backup.sql"
    
    print_success "Database backup created: $BACKUP_DIR/database_backup.sql.gz"
}

# Function to deploy services
deploy_services() {
    print_status "Deploying services..."
    
    # Replaces only the containers that changed. The migrate service runs
    # before the API and agent start. --wait returns once everything is
    # healthy, and fails if something is not; the agent downloads its
    # embedding model on the first start, hence the long timeout.
    if ! compose up -d --remove-orphans --wait --wait-timeout 600; then
        compose ps -a
        compose logs --tail 50
        print_error "Services failed to start"
        exit 1
    fi

    print_success "Services deployed successfully!"
}

# Function to run database migrations
run_migrations() {
    # Elsewhere the compose migrate service has already run them.
    if [[ "$ENVIRONMENT" != "development" ]]; then
        return 0
    fi

    print_status "Running database migrations..."
    pnpm --filter @petra/api run db:migrate
    
    print_success "Database migrations completed!"
}

# Function to verify deployment
verify_deployment() {
    print_status "Verifying deployment..."
    
    # Development runs only postgres and redis in containers.
    local services=("postgres" "redis")
    if [[ "$ENVIRONMENT" != "development" ]]; then
        services+=("api" "agent" "web" "caddy")
    fi

    for service in "${services[@]}"; do
        if [[ -n "$(compose ps -q --status running "$service")" ]]; then
            print_success "$service is running"
        else
            print_error "$service is not running"
            return 1
        fi
    done
    
    # Health checks
    local health_endpoints=()
    if [[ "$ENVIRONMENT" != "development" ]]; then
        health_endpoints=(
            "http://$(compose port api 3001)/health"
            "http://127.0.0.1:3000/api/health"
        )
    fi
    
    for endpoint in "${health_endpoints[@]}"; do
        if curl -f -s "$endpoint" > /dev/null; then
            print_success "Health check passed: $endpoint"
        else
            print_warning "Health check failed: $endpoint"
        fi
    done

    # The agent publishes no port, so it is probed from inside its container.
    if [[ "$ENVIRONMENT" != "development" ]]; then
        if compose exec -T agent python -c \
            "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3002/health', timeout=5)"; then
            print_success "Health check passed: agent /health"
        else
            print_warning "Health check failed: agent /health"
        fi
    fi
    
    print_success "Deployment verification completed!"
}

# Function to show deployment summary
show_summary() {
    print_success "Deployment completed successfully!"
    echo ""
    echo "Environment: $ENVIRONMENT"
    echo "Services:"
    compose ps
    echo ""
    
    if [[ "$ENVIRONMENT" == "development" ]]; then
        echo "Access URLs:"
        echo "  Web App: http://localhost:3000"
        echo "  API: http://localhost:3001"
        echo "  Database Admin: http://localhost:8080"
        echo "  Redis Admin: http://localhost:8081"
    else
        echo "Web app and API: the SITE_ADDRESS set in docker/.env"
    fi
    
    echo ""
    echo "To view logs: docker compose -f $COMPOSE_FILE logs -f"
    echo "To stop services: docker compose -f $COMPOSE_FILE down"
}

# Main deployment flow
main() {
    print_status "Petra AI Deployment Script"
    print_status "Environment: $ENVIRONMENT"
    echo ""
    
    # Pre-deployment checks
    run_tests
    build_images
    backup_database
    
    # Deployment
    deploy_services
    run_migrations
    verify_deployment
    
    # Post-deployment
    show_summary
}

# Run main function
main
