import com.fasterxml.jackson.databind.DeserializationFeature;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.openlattice.chronicle.configuration.JacksonSecurityConfig;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.lang.reflect.Parameter;
import java.lang.reflect.ParameterizedType;
import java.lang.reflect.Type;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;
import org.springframework.context.annotation.ClassPathScanningCandidateComponentProvider;
import org.springframework.core.annotation.AnnotatedElementUtils;
import org.springframework.core.type.filter.AnnotationTypeFilter;
import org.springframework.http.ResponseEntity;
import org.springframework.http.server.PathContainer;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestMethod;
import org.springframework.web.bind.annotation.RestController;
import org.springframework.web.util.pattern.PathPatternParser;

/**
 * Server half of tests/security/android-wire-contract.py, run in Java's source mode on one server's classpath.
 * Every request in wire/requests.json (what the Android build sends, written by its ServerWireFixtureTest) must have
 * a route on this server, and every JSON body must decode with the server's strict mapper into the type that route
 * declares. Sensor bursts must pass the same binary parser used by the server controller.
 * Each reply seed is read into the route's return type, without refusing fields this server does not know,
 * and written back as this server sends it, for the phone half to read.
 */
class AndroidWireContract {
    record Route(String pattern, RequestMapping mapping, Method method) {
        int conditions() {
            return mapping.headers().length + mapping.consumes().length + mapping.method().length;
        }
    }

    public static void main(String[] args) throws Exception {
        Path wire = Path.of(args[0]);
        Path replies = Files.createDirectories(Path.of(args[1]));
        ObjectMapper mapper = new JacksonSecurityConfig().secureObjectMapper();
        if (!mapper.isEnabled(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES)) {
            throw new AssertionError("The server's request decoder must reject unknown properties");
        }
        ObjectMapper loose = mapper.copy().configure(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES, false);
        List<Route> routes = routes();
        List<String> failures = new ArrayList<>();
        int bodies = 0;
        int binary = 0;
        int written = 0;
        JsonNode requests = new ObjectMapper().readTree(wire.resolve("requests.json").toFile());
        if (!requests.isArray() || requests.isEmpty()) throw new AssertionError("requests.json names no request");
        for (JsonNode request : requests) {
            String name = request.path("method").asText() + " " + request.path("path").asText();
            Route route = match(routes, request);
            if (route == null) {
                failures.add(name + ": this server has no such route");
                continue;
            }
            String body = request.path("body").asText("");
            if (!body.isEmpty()) {
                Parameter parameter = bodyParameter(route.method());
                String media = mediaType(request);
                if (parameter == null) {
                    failures.add(name + ": this server reads no request body on this route");
                } else if (media.equals("application/x-protobuf") && parameter.getType() == byte[].class) {
                    try {
                        readSensorBursts(wire.resolve(body));
                        binary++;
                    } catch (Exception error) {
                        failures.add(name + " (" + body + "): sensor decoder failed: " + error.getClass().getSimpleName());
                    }
                } else if (media.equals("application/json") && parameter.getType() != byte[].class) {
                    try {
                        mapper.readValue(wire.resolve(body).toFile(), mapper.constructType(parameter.getParameterizedType()));
                        bodies++;
                    } catch (Exception error) {
                        failures.add(name + " (" + body + "): " + error.getClass().getSimpleName() + ": "
                            + String.valueOf(error.getMessage()).lines().findFirst().orElse(""));
                    }
                } else {
                    failures.add(name + " (" + body + "): no matching decoder for " + media);
                }
            }
            String seed = request.path("reply").asText("");
            if (!seed.isEmpty()) {
                try {
                    Object value = loose.readValue(wire.resolve(seed).toFile(), loose.constructType(replyType(route.method())));
                    Files.write(replies.resolve(seed), mapper.writeValueAsBytes(value));
                    written++;
                } catch (Exception error) {
                    failures.add(name + " reply (" + seed + "): " + error.getClass().getSimpleName() + ": "
                        + String.valueOf(error.getMessage()).lines().findFirst().orElse(""));
                }
            }
        }
        failures.forEach(failure -> System.err.println("REFUSED " + failure));
        if (!failures.isEmpty()) {
            System.err.println("This server refuses " + failures.size() + " of the Android build's " + requests.size() + " requests");
            System.exit(1);
        }
        System.out.println("Server contract: " + requests.size() + " Android requests have routes, " + bodies
            + " JSON bodies decoded strictly, " + binary + " protobuf bodies decoded, " + written + " replies written");
    }

    // Keep the replay runnable against older server classpaths without the burst decoder.
    private static void readSensorBursts(Path body) throws Exception {
        Method parse = Class.forName("com.openlattice.chronicle.storage.SensorCaptureKt")
            .getMethod("parseSensorUpload", byte[].class);
        Object captures = parse.invoke(null, (Object) Files.readAllBytes(body));
        if (!(captures instanceof List<?> rows) || rows.isEmpty()) throw new IllegalArgumentException("No sensor captures");
    }

    private static List<Route> routes() throws Exception {
        var scanner = new ClassPathScanningCandidateComponentProvider(false);
        scanner.addIncludeFilter(new AnnotationTypeFilter(RestController.class));
        List<Route> routes = new ArrayList<>();
        for (var candidate : scanner.findCandidateComponents("com.openlattice.chronicle")) {
            Class<?> controller = Class.forName(candidate.getBeanClassName(), false, AndroidWireContract.class.getClassLoader());
            RequestMapping onClass = AnnotatedElementUtils.findMergedAnnotation(controller, RequestMapping.class);
            String[] prefixes = onClass == null || onClass.path().length == 0 ? new String[] {""} : onClass.path();
            for (Method method : controller.getMethods()) {
                if (Modifier.isStatic(method.getModifiers()) || method.isBridge()) continue;
                RequestMapping mapping = AnnotatedElementUtils.findMergedAnnotation(method, RequestMapping.class);
                if (mapping == null) continue;
                String[] paths = mapping.path().length == 0 ? new String[] {""} : mapping.path();
                for (String prefix : prefixes) for (String path : paths) routes.add(new Route(prefix + path, mapping, method));
            }
        }
        if (routes.isEmpty()) throw new AssertionError("Found no Spring routes on the server classpath");
        return routes;
    }

    /** The route Spring would choose: the path and method match, then its header and media type conditions. */
    private static Route match(List<Route> routes, JsonNode request) {
        String path = request.path("path").asText();
        String method = request.path("method").asText();
        String media = mediaType(request);
        // The self-host proxy and the servlet mapping serve the same controllers with and without /chronicle.
        List<String> paths = path.startsWith("/chronicle/") ? List.of(path, path.substring("/chronicle".length())) : List.of(path);
        var parser = new PathPatternParser();
        return routes.stream()
            .filter(route -> paths.stream().anyMatch(it -> parser.parse(route.pattern()).matches(PathContainer.parsePath(it))))
            .filter(route -> route.mapping().method().length == 0
                || List.of(route.mapping().method()).contains(RequestMethod.valueOf(method)))
            .filter(route -> route.mapping().consumes().length == 0 || media.isEmpty()
                || List.of(route.mapping().consumes()).stream().anyMatch(it -> media.equals(it.toLowerCase(Locale.ROOT))))
            .filter(route -> List.of(route.mapping().headers()).stream().allMatch(it -> headerCondition(request, it)))
            .max(Comparator.comparingInt(Route::conditions))
            .orElse(null);
    }

    private static boolean headerCondition(JsonNode request, String expression) {
        boolean absent = expression.startsWith("!");
        int unequal = expression.indexOf("!=");
        int equal = expression.indexOf('=');
        if (absent) return header(request, expression.substring(1)).isEmpty() && !hasHeader(request, expression.substring(1));
        if (unequal > 0) return !header(request, expression.substring(0, unequal)).equals(expression.substring(unequal + 2));
        if (equal > 0) return header(request, expression.substring(0, equal)).equals(expression.substring(equal + 1));
        return hasHeader(request, expression);
    }

    private static boolean hasHeader(JsonNode request, String name) {
        var names = request.path("headers").fieldNames();
        while (names.hasNext()) if (names.next().equalsIgnoreCase(name)) return true;
        return false;
    }

    private static String mediaType(JsonNode request) {
        return header(request, "Content-Type").split(";", 2)[0].trim().toLowerCase(Locale.ROOT);
    }

    private static String header(JsonNode request, String name) {
        var fields = request.path("headers").fields();
        while (fields.hasNext()) {
            var field = fields.next();
            if (field.getKey().equalsIgnoreCase(name)) return field.getValue().asText();
        }
        return "";
    }

    private static Parameter bodyParameter(Method method) {
        for (Parameter parameter : method.getParameters()) {
            if (parameter.isAnnotationPresent(RequestBody.class)) return parameter;
        }
        return null;
    }

    private static Type replyType(Method method) {
        Type type = method.getGenericReturnType();
        if (type instanceof ParameterizedType wrapped && wrapped.getRawType() == ResponseEntity.class) {
            return wrapped.getActualTypeArguments()[0];
        }
        return type;
    }
}
