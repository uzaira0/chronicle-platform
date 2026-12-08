import java.io.FileInputStream;
import java.io.OutputStream;
import java.nio.charset.StandardCharsets;
import java.security.KeyStore;
import javax.net.ssl.KeyManagerFactory;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLServerSocket;
import javax.net.ssl.SSLSocket;

/**
 * A TLS server with the JVM's default named groups, as the backend's Jetty connector uses them
 * (rhizome JettyLoam sets none), serving the PKCS#12 store cert-init writes for the backend.
 */
public final class JsseServerProbe {
    public static void main(String[] args) throws Exception {
        KeyStore store = KeyStore.getInstance("PKCS12");
        try (FileInputStream in = new FileInputStream(args[0])) {
            store.load(in, new char[0]);
        }
        KeyManagerFactory keys = KeyManagerFactory.getInstance(KeyManagerFactory.getDefaultAlgorithm());
        keys.init(store, new char[0]);
        SSLContext context = SSLContext.getInstance("TLS");
        context.init(keys.getKeyManagers(), null, null);
        try (SSLServerSocket server = (SSLServerSocket) context.getServerSocketFactory().createServerSocket(Integer.parseInt(args[1]))) {
            System.out.println("listening " + System.getProperty("java.version"));
            while (true) {
                try (SSLSocket socket = (SSLSocket) server.accept()) {
                    socket.startHandshake();
                    OutputStream out = socket.getOutputStream();
                    out.write((socket.getSession().getProtocol() + "\n").getBytes(StandardCharsets.US_ASCII));
                    out.flush();
                } catch (java.io.IOException refused) {
                    System.out.println("handshake refused: " + refused.getMessage());
                }
            }
        }
    }
}
