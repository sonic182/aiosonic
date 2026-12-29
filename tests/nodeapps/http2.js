
const { createSecureServer, constants } = require('http2');
const { readFileSync, createReadStream } = require('fs');

const cert = readFileSync('tests/files/certs/server.cert');
const key = readFileSync('tests/files/certs/server.key');

var myArgs = process.argv.slice(2);

async function writeAndDrain(size, stream) {
  stream.respond({ ':status': 200 });
  const chunk = Buffer.alloc(16384, 'a');
  for (let left = size; left > 0; left -= chunk.length) {
    if (!stream.write(chunk.subarray(0, left))) {
      await new Promise((resolve) => stream.once('drain', resolve));
    }
  }
  stream.end();
}


function onRequest(req, res) {
  if (req.url.startsWith('/drain/')) {
    return writeAndDrain(Number(req.url.slice(7)), req.stream);
  }
  switch(req.url) {
    case '/sample.png':
    streamFile("sample.png", res);
    break;

    case '/never-ends':
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.write('partial body');
    break;

    case '/reset-body':
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.write('partial body', () => req.stream.close(constants.NGHTTP2_CANCEL));
    break;

    case '/two-chunks':
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.write('first chunk ', () => res.end('last chunk'));
    break;

    case '/reset':
      req.stream.close(constants.NGHTTP2_INTERNAL_ERROR);
    break;

    case '/cookies':
      res.setHeader('set-cookie', ['sid=h2-session; Secure; Path=/', 'bad/name=1']);
      res.writeHead(200, { 'content-type': 'text/plain' });
      res.end(req.headers.cookie || 'no cookies');
    break;

    case '/redirect':
      req.resume()
      req.on('end', () => {
        res.writeHead(308, { 'location': '/posted' });
        res.end()
      })
    break;

    case '/posted':
      let data = ''
      req.on('data', (chunk) => {
        console.log(`--- Received chunk: ${chunk}`)
        data += chunk
      })
      req.on('end', () => {
        console.log("--- end chunk")
        res.writeHead(200, { 'content-type': 'text/plain' });
        res.end(data)
      })
    break;

    default:
    res.writeHead(200, { 'content-type': 'text/plain' });
    res.end('Hello World')
    break;
  }
}


function streamFile(filename, res) {
  // This line opens the file as a readable stream
  var readStream = createReadStream(`tests/${filename}`);

  // This will wait until we know the readable stream is actually valid before piping
  readStream.on('open', function () {
    // This just pipes the read stream to the response object (which goes to the client)
    readStream.pipe(res);
  });

  // This catches any errors that happen while creating the readable stream (usually invalid names)
  readStream.on('error', function(err) {
    console.log("--- err")
    console.log(err)
    res.end(err);
  });
}


createSecureServer(
  { cert, key, allowHTTP1: true },
  onRequest
).listen(myArgs[0], "0.0.0.0");
console.log(`server listen on port ${myArgs[0]}`);
